"""Application factory and configuration.

All configuration comes from environment variables (see `Config.from_env`), so the same
code runs locally and in a container.
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from . import api, apikeys, auth, db, mcp_server, oauth, pages, quest_pages, web

HERE = Path(__file__).parent


def _env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(f"BLENKU_{name}") or default


@dataclass
class Config:
    db_path: Path
    tz: str = "Europe/Berlin"
    host: str = "127.0.0.1"
    port: int = 8765
    idp: auth.WorkOS | auth.Google | None = None   # sign-in provider; None: local mode
    secret_key: str = ""                 # signs session cookies; needed with sign-in
    public_url: str = ""                 # e.g. https://quests.nthings.ai; default: from requests
    operator: str = ""                   # who runs this deployment (legal pages), one line
    contact: str = ""                    # support / privacy contact email

    @classmethod
    def from_env(cls) -> "Config":
        idp = None
        if _env("WORKOS_CLIENT_ID") and _env("WORKOS_API_KEY"):
            idp = auth.WorkOS(_env("WORKOS_CLIENT_ID"), _env("WORKOS_API_KEY"))
        elif _env("GOOGLE_CLIENT_ID") and _env("GOOGLE_CLIENT_SECRET"):
            idp = auth.Google(_env("GOOGLE_CLIENT_ID"), _env("GOOGLE_CLIENT_SECRET"))
        return cls(
            db_path=Path(_env("DB", str(HERE.parent / "data" / "blenku.db"))),
            tz=_env("TZ", "Europe/Berlin"),
            host=_env("HOST", "127.0.0.1"),
            port=int(_env("PORT") or os.environ.get("PORT") or "8765"),
            idp=idp,
            secret_key=_env("SECRET_KEY", ""),
            public_url=(_env("PUBLIC_URL", "") or "").rstrip("/"),
            operator=_env("OPERATOR", ""), contact=_env("CONTACT", ""),
        )


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


# Paths served by the MCP app: the MCP endpoint and the OAuth server around it.
MCP_PATHS = ("/mcp", "/authorize", "/token", "/register", "/revoke",
             "/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource")


class App:
    """Sends MCP and OAuth paths to the MCP app, everything else to the main app."""

    def __init__(self, main: Starlette, mcp_app):
        self.main, self.mcp_app = main, mcp_app
        self.state = main.state

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] == "http" and any(path == p or path.startswith(p + "/") for p in MCP_PATHS):
            await self.mcp_app(scope, receive, send)
        else:
            await self.main(scope, receive, send)


class BearerUser:
    """Lets the JSON API act for the user of a bearer credential: a personal API key
    (`blk_…`) or a connector access token. Read-only keys may only read."""

    def __init__(self, app, provider: oauth.Provider | None, db_path=None, now=None):
        self.app, self.provider, self.db_path, self.now = app, provider, db_path, now

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self.provider and scope["path"].startswith("/api/"):
            header = dict(scope["headers"]).get(b"authorization", b"").decode()
            if header.lower().startswith("bearer "):
                credential = header[7:].strip()
                if credential.startswith(apikeys.PREFIX):
                    found = apikeys.check(self.db_path, credential, self.now())
                    user, access = found if found else (None, None)
                else:
                    token = await self.provider.load_access_token(credential)
                    user, access = (int(token.subject), "write") if token else (None, None)
                if user is None:
                    await JSONResponse({"error": "invalid or expired credentials"}, 401)(scope, receive, send)
                    return
                if access == "read" and scope["method"] not in ("GET", "HEAD", "OPTIONS"):
                    await JSONResponse({"error": "this API key is read-only"}, 403)(scope, receive, send)
                    return
                scope["blenku.user"] = user
        await self.app(scope, receive, send)


def create_app(config: Config, *, now: Callable[[], datetime] = utcnow) -> App:
    if config.idp and len(config.secret_key) < 32:
        raise SystemExit("BLENKU_SECRET_KEY must be set (32+ characters) when sign-in is on")
    if config.idp and not config.public_url.startswith(("https://", "http://localhost")):
        raise SystemExit("BLENKU_PUBLIC_URL must be the https:// URL of this deployment when sign-in is on")
    db.migrate(config.db_path)
    https = config.public_url.startswith("https://")
    provider = oauth.Provider(config.db_path, config.public_url) if config.idp else None
    mcp = mcp_server.create_server(config.db_path, now=now, base_url=config.public_url or None,
                                   provider=provider)
    mcp_app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True,
                                      json_response=True, host="0.0.0.0")

    @asynccontextmanager
    async def lifespan(app):
        async with mcp_app.router.lifespan_context(mcp_app):
            yield

    main = Starlette(
        routes=[
            Mount("/api", routes=api.routes),
            Mount("/static", app=StaticFiles(directory=HERE / "static"), name="static"),
            *auth.routes,
            *oauth.routes,
            *pages.routes,
            *quest_pages.routes,
            *web.routes,
        ],
        middleware=[
            Middleware(auth.SameOrigin),
            Middleware(SessionMiddleware, secret_key=config.secret_key or secrets.token_hex(32),
                       session_cookie="blenku_session", max_age=60 * 60 * 24 * 30,
                       same_site="lax", https_only=https),
            Middleware(BearerUser, provider=provider, db_path=config.db_path, now=now),
        ],
        exception_handlers=web.exception_handlers,
        lifespan=lifespan,
    )
    main.state.idp = config.idp
    main.state.public_url = config.public_url
    main.state.operator = config.operator
    main.state.contact = config.contact
    main.state.oauth = provider
    main.state.db_path = config.db_path
    main.state.tz = ZoneInfo(config.tz)
    main.state.now = now
    return App(main, mcp_app)
