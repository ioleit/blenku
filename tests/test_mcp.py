"""The MCP connector end to end, as Claude uses it: discovery, dynamic registration,
authorization with consent, PKCE token exchange, tool calls, refresh rotation."""
import base64
import hashlib
import json
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from conftest import FakeIdp
from blenku.app import Config, create_app

BASE = "https://blenku.test"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json",
               "mcp-protocol-version": "2025-06-18"}


@pytest.fixture
def app(db_path, clock):
    idp = FakeIdp()
    for who in ("alice", "bob"):
        idp.add(who)
    return create_app(Config(db_path=db_path, idp=idp, secret_key="k" * 32, public_url=BASE), now=clock)


@pytest.fixture
def client(app):
    with TestClient(app, base_url=BASE, follow_redirects=False) as c:
        yield c


def sign_in(c: TestClient, who: str) -> None:
    r = c.get("/auth/start")
    state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    assert c.get(f"/auth/callback?state={state}&code={who}").status_code == 303


def connect(c: TestClient, who: str, redirect_uri: str = CALLBACK, register_uri: str = CALLBACK) -> dict:
    """Do Claude's whole connect flow for `who`; returns the token response."""
    r = c.get("/mcp", headers=MCP_HEADERS)
    assert r.status_code == 401
    assert 'resource_metadata="https://blenku.test/.well-known/oauth-protected-resource/mcp"' \
        in r.headers["www-authenticate"]
    prm = c.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == f"{BASE}/mcp" and prm["authorization_servers"][0].rstrip("/") == BASE
    meta = c.get("/.well-known/oauth-authorization-server").json()
    assert meta["code_challenge_methods_supported"] == ["S256"]

    reg = c.post("/register", json={
        "client_name": "Claude", "redirect_uris": [register_uri], "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
    })
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = c.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
        "scope": "quests", "resource": f"{BASE}/mcp"})
    assert r.status_code == 302, r.text
    consent = urlsplit(r.headers["location"])
    assert consent.path == "/oauth/consent"
    assert c.get(consent.path + "?" + consent.query).headers["location"].startswith("/signin")
    sign_in(c, who)
    page = c.get(consent.path + "?" + consent.query)
    assert page.status_code == 200 and "Connect Claude?" in page.text
    rid = parse_qs(consent.query)["request"][0]
    r = c.post("/oauth/consent", data={"request": rid, "answer": "allow"},
               headers={"origin": BASE})
    back = urlsplit(r.headers["location"])
    q = parse_qs(back.query)
    assert q["state"] == ["xyz"] and back.path == urlsplit(redirect_uri).path

    tok = c.post("/token", data={
        "grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": redirect_uri,
        "client_id": client_id, "code_verifier": verifier, "resource": f"{BASE}/mcp"})
    assert tok.status_code == 200, tok.text
    again = c.post("/token", data={
        "grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": redirect_uri,
        "client_id": client_id, "code_verifier": verifier})
    assert again.status_code == 400, "a code works once"
    return {**tok.json(), "client_id": client_id}


def call(c: TestClient, token: str, method: str, params: dict | None = None):
    r = c.post("/mcp", headers={**MCP_HEADERS, "authorization": f"Bearer {token}"},
               json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert r.status_code == 200, r.text
    return r.json()


def tool(c, token, name, **args):
    return call(c, token, "tools/call", {"name": name, "arguments": args})["result"]


def data(res: dict):
    """A tool result's JSON payload."""
    assert not res.get("isError"), res
    return json.loads(res["content"][0]["text"])


def test_connect_and_use_tools(client):
    tok = connect(client, "alice")
    access = tok["access_token"]

    tools = call(client, access, "tools/list")["result"]["tools"]
    for t in tools:
        ann = t["annotations"]
        assert t.get("title") and "readOnlyHint" in ann and "destructiveHint" in ann, t["name"]
        assert len(t["name"]) <= 64
    names = {t["name"]: t["annotations"] for t in tools}
    assert names["list_quests"]["readOnlyHint"] is True
    assert names["delete_quest"]["destructiveHint"] is True

    res = tool(client, access, "start_quest", title="Repair the sink",
               objectives=["Find a plumber", "Pay"], track=True)
    quest = data(res)
    assert quest["tracked"] and quest["objectives_total"] == 2
    res = tool(client, access, "log_update", quest_id=quest["id"],
               text="Call back the plumber", next_move="call")
    assert data(res)["next_move"]["move"] == "call"
    assert "Repair the sink" in client.get("/").text  # alice's session sees it

    res = tool(client, access, "complete_quest", quest_id=99999)
    assert res["isError"] and "does not exist" in res["content"][0]["text"]


def test_tokens_act_only_for_their_user(client):
    a = b = client  # one client (one server lifespan); tokens, not cookies, say who
    ta = connect(client, "alice")["access_token"]
    client.cookies.clear()
    tb = connect(client, "bob")["access_token"]
    client.cookies.clear()
    if True:
        qid = data(tool(a, ta, "start_quest", title="Alice only"))["id"]
        log = data(tool(b, tb, "list_quests"))
        assert log["story"] == [] and log["side"] == []
        res = tool(b, tb, "get_quest", quest_id=qid)
        assert res["isError"]
        r = b.get(f"/api/quests/{qid}", headers={"authorization": f"Bearer {ta}"})
        assert r.status_code == 200, "the API takes access tokens too"
        assert b.get("/api/quests", headers={"authorization": "Bearer nope"}).status_code == 401


def test_refresh_rotates_and_old_refresh_token_is_invalid_grant(client):
    tok = connect(client, "alice")
    r = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                    "client_id": tok["client_id"]})
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["refresh_token"] != tok["refresh_token"]
    r = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                    "client_id": tok["client_id"]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert "result" in call(client, new["access_token"], "tools/list")


def test_revoke_and_disconnect(client):
    tok = connect(client, "alice")
    # the SDK wants client_secret present even for public clients
    r = client.post("/revoke", data={"token": tok["refresh_token"], "client_id": tok["client_id"],
                                     "client_secret": ""})
    assert r.status_code == 200
    r = client.post("/mcp", headers={**MCP_HEADERS, "authorization": f"Bearer {tok['access_token']}"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401

    client.cookies.clear()
    tok = connect(client, "alice")
    assert "Claude" in client.get("/account").text
    client.post("/oauth/disconnect", data={"client_id": tok["client_id"]}, headers={"origin": BASE})
    r = client.post("/mcp", headers={**MCP_HEADERS, "authorization": f"Bearer {tok['access_token']}"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401


def test_loopback_redirect_matches_any_port(client):
    """Claude Code registers http://localhost/callback and listens on a random port."""
    tok = connect(client, "alice", redirect_uri="http://localhost:53682/callback",
                  register_uri="http://localhost/callback")
    assert tok["access_token"]


def test_deny_sends_access_denied(client):
    sign_in(client, "alice")
    reg = client.post("/register", json={"client_name": "Claude", "redirect_uris": [CALLBACK],
                                         "token_endpoint_auth_method": "none"}).json()
    r = client.get("/authorize", params={
        "response_type": "code", "client_id": reg["client_id"], "redirect_uri": CALLBACK,
        "code_challenge": "x" * 43, "code_challenge_method": "S256", "state": "s"})
    rid = parse_qs(urlsplit(r.headers["location"]).query)["request"][0]
    r = client.post("/oauth/consent", data={"request": rid, "answer": "deny"}, headers={"origin": BASE})
    assert parse_qs(urlsplit(r.headers["location"]).query)["error"] == ["access_denied"]


def test_local_mode_mcp_needs_no_token(db_path, clock):
    app = create_app(Config(db_path=db_path), now=clock)
    with TestClient(app) as c:
        r = c.post("/mcp", headers=MCP_HEADERS,
                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "start_quest", "arguments": {"title": "Local quest"}}})
        assert r.status_code == 200 and "Local quest" in c.get("/").text
