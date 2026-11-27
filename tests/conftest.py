"""Shared fixtures.

`clock` is a controllable clock injected into the app, so tests can move time forward
(e.g. past the end of a time block). Browser tests run the real server in a thread on a
free port, against a fresh database, with the same clock.
"""
from __future__ import annotations

import os
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import uvicorn
from starlette.testclient import TestClient

from blenku import db
from blenku.app import Config, create_app

ARTIFACTS = Path(__file__).parent.parent / "test-artifacts"


class Clock:
    def __init__(self, start: datetime):
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw) -> None:
        self.t += timedelta(**kw)


@pytest.fixture
def clock() -> Clock:
    # 10:00 Berlin time on a Saturday; far from midnight and DST changes
    return Clock(datetime(2026, 11, 21, 9, 0, 0, tzinfo=timezone.utc))


@pytest.fixture
def db_path(tmp_path) -> Path:
    return tmp_path / "blenku.db"


@pytest.fixture
def conn(db_path):
    db.migrate(db_path)
    c = db.connect(db_path, user=db.LOCAL_USER)
    yield c
    c.close()


@pytest.fixture
def app(db_path, clock):
    return create_app(Config(db_path=db_path), now=clock)


@pytest.fixture
def client(app):
    with TestClient(app, follow_redirects=False) as c:
        yield c


# ------------------------------------------------------------------ browser


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live_server(app):
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)


@pytest.fixture(scope="session")
def pw():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        yield p


@pytest.fixture(scope="session")
def webkit(pw):
    b = pw.webkit.launch()
    yield b
    b.close()


@pytest.fixture(scope="session")
def chromium(pw):
    b = pw.chromium.launch()
    yield b
    b.close()


def _page(browser, live_server, request, **context_args):
    ctx = browser.new_context(base_url=live_server, **context_args)
    page = ctx.new_page()
    page.set_default_timeout(5000)
    errors: list[str] = []
    page.on("console", lambda m: errors.append(f"console {m.type}: {m.text}") if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(f"page error: {e}"))
    page.on("response", lambda r: errors.append(f"HTTP {r.status} {r.url}")
            if r.status >= 500 or (r.status == 404 and "/static/" in r.url) else None)
    page.on("dialog", lambda d: d.accept())  # confirm() on delete buttons
    yield page
    failed = getattr(request.node, "rep_call", None)
    if failed is not None and failed.failed:
        ARTIFACTS.mkdir(exist_ok=True)
        page.screenshot(path=str(ARTIFACTS / f"{request.node.name}.png"), full_page=True)
    ctx.close()
    assert not errors, "browser reported errors:\n" + "\n".join(errors)


@pytest.fixture
def phone(pw, live_server, request):
    """iPhone 13 profile in WebKit: 390x664 viewport, touch, mobile Safari engine.
    BLENKU_PHONE_BROWSER=chromium uses Chromium with the same profile, for hosts
    without WebKit's system libraries; it does not catch Safari-only problems."""
    profile = dict(pw.devices["iPhone 13"])
    if os.environ.get("BLENKU_PHONE_BROWSER") == "chromium":
        profile.pop("default_browser_type", None)
        browser = request.getfixturevalue("chromium")
    else:
        browser = request.getfixturevalue("webkit")
    yield from _page(browser, live_server, request, **profile)


@pytest.fixture
def desktop(chromium, live_server, request):
    """Laptop: Chromium at 1280x800 with a mouse."""
    yield from _page(chromium, live_server, request, viewport={"width": 1280, "height": 800})


@pytest.fixture(params=["phone", "desktop"])
def any_page(request):
    """Run a test once on each form factor."""
    return request.getfixturevalue(request.param)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)


def pytest_collection_modifyitems(items):
    for item in items:
        if {"phone", "desktop", "any_page"} & set(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.ui)


LONG_TITLE = ("Find out why the pellet boiler keeps reporting a feed fault every morning "
              "around six and whether the auger sensor needs replacing")


@pytest.fixture
def seeded(conn, clock):
    """A small realistic workshop backlog. Returns {name: id}."""
    from blenku import store
    now = clock()
    ids = {}
    ids["shelf"] = store.create_task(conn, "Build garage shelf", now=now)
    ids["wood"] = store.create_task(conn, "Buy wood", now=now, parent_id=ids["shelf"])
    ids["cut"] = store.create_task(conn, "Cut boards", now=now, parent_id=ids["shelf"])
    ids["bike"] = store.create_task(conn, "Fix bike light", now=now)
    ids["boiler"] = store.create_task(conn, LONG_TITLE, now=now)
    ids["wled"] = store.create_task(conn, "Flash new WLED firmware", now=now)
    ids["done"] = store.create_task(conn, "Sweep the workshop", now=now, status="done")
    store.add_blocker(conn, ids["wood"], ids["cut"], now=now)
    return ids


class FakeIdp:
    """Sign-in provider for tests: the 'code' names the account, and the PKCE verifier
    must match the challenge sent to authorize_url."""
    name = "Fake"

    def __init__(self):
        self.accounts: dict[str, dict] = {}
        self.challenges: dict[str, str] = {}

    def add(self, code: str, **over) -> None:
        self.accounts[code] = {"email": f"{code}@example.com", "name": code.upper(),
                               "email_verified": True, **over}

    def authorize_url(self, redirect_uri: str, state: str, challenge: str) -> str:
        from urllib.parse import urlencode
        self.challenges[state] = challenge
        return "https://idp.test/authorize?" + urlencode(
            {"redirect_uri": redirect_uri, "state": state, "code_challenge": challenge})

    async def exchange(self, code: str, redirect_uri: str, verifier: str):
        import base64
        import hashlib
        from blenku.auth import Identity, SignInFailed
        digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if digest not in self.challenges.values() or code not in self.accounts:
            raise SignInFailed("bad code or verifier")
        a = self.accounts[code]
        return Identity(f"fake:{code}", a["email"], a["name"], a["email_verified"])
