"""Sign-in, sessions, and who a request acts for.

Without a sign-in provider the app runs in local mode: no sign-in, everything belongs to the
built-in local user (for a trusted network and for tests). With one, every page needs a
signed-in user, and each user only ever sees their own data.

Providers: WorkOS AuthKit (hosted sign-in page with Google, email and more; set up from the
API, no console steps) or plain Google. Both use the authorization code flow with PKCE and
give us an `Identity`; users are keyed by '<provider>:<account id>'.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from . import db, store


@dataclass
class Identity:
    external_id: str
    email: str
    name: str
    email_verified: bool


class SignInFailed(Exception):
    pass


@dataclass
class WorkOS:
    """WorkOS AuthKit (User Management API)."""
    client_id: str
    api_key: str
    name = "WorkOS"
    base = "https://api.workos.com/user_management"

    def authorize_url(self, redirect_uri: str, state: str, challenge: str) -> str:
        return f"{self.base}/authorize?" + urlencode({
            "client_id": self.client_id, "redirect_uri": redirect_uri, "response_type": "code",
            "provider": "authkit", "state": state, "code_challenge": challenge,
            "code_challenge_method": "S256",
        })

    async def exchange(self, code: str, redirect_uri: str, verifier: str) -> Identity:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"{self.base}/authenticate", json={
                "client_id": self.client_id, "client_secret": self.api_key,
                "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            })
        if r.status_code != 200:
            raise SignInFailed(f"WorkOS refused the sign-in ({r.status_code})")
        u = r.json().get("user") or {}
        if not u.get("id"):
            raise SignInFailed("WorkOS sent no user")
        name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x)
        return Identity(f"workos:{u['id']}", u.get("email") or "", name, bool(u.get("email_verified")))


@dataclass
class Google:
    """Google directly, with your own OAuth client. The ID token comes straight from Google's
    token endpoint over TLS, so its claims are read without checking the signature (Google's
    own guidance for this case)."""
    client_id: str
    client_secret: str
    name = "Google"

    def authorize_url(self, redirect_uri: str, state: str, challenge: str) -> str:
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": self.client_id, "redirect_uri": redirect_uri, "response_type": "code",
            "scope": "openid email profile", "state": state, "code_challenge": challenge,
            "code_challenge_method": "S256", "prompt": "select_account",
        })

    async def exchange(self, code: str, redirect_uri: str, verifier: str) -> Identity:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post("https://oauth2.googleapis.com/token", data={
                "code": code, "client_id": self.client_id, "client_secret": self.client_secret,
                "redirect_uri": redirect_uri, "grant_type": "authorization_code",
                "code_verifier": verifier,
            })
        if r.status_code != 200:
            raise SignInFailed(f"Google refused the sign-in ({r.status_code})")
        try:
            payload = r.json()["id_token"].split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except (KeyError, IndexError, ValueError) as e:
            raise SignInFailed("no usable ID token from Google") from e
        if claims.get("aud") != self.client_id or not claims.get("sub"):
            raise SignInFailed("that sign-in was not meant for this app")
        return Identity(f"google:{claims['sub']}", claims.get("email", ""), claims.get("name", ""),
                        bool(claims.get("email_verified")))


class NotSignedIn(Exception):
    pass


def enabled(request: Request) -> bool:
    return request.app.state.idp is not None


def public_url(request: Request) -> str:
    """Base URL of this deployment, without a trailing slash."""
    return request.app.state.public_url or str(request.base_url).rstrip("/")


def user_id(request: Request) -> int:
    """The user a request acts for. Raises NotSignedIn when sign-in is needed."""
    if not enabled(request):
        return db.LOCAL_USER
    uid = request.scope.get("blenku.user")  # set for requests with a bearer token
    if uid is None:
        uid = request.session.get("uid")
    if uid is None:
        raise NotSignedIn()
    return uid


def connect(request: Request):
    """A database connection acting for the request's user."""
    return db.connect(request.app.state.db_path, user=user_id(request))


def signin_redirect(request: Request) -> RedirectResponse:
    nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse("/signin?" + urlencode({"next": nxt}), status_code=303)


def _safe_next(value: str | None) -> str:
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/"


# --------------------------------------------------------------------- sign-in flow


async def start(request: Request):
    idp = request.app.state.idp
    if idp is None:
        return RedirectResponse("/", status_code=303)
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    request.session["signin"] = {"state": state, "verifier": verifier,
                                 "next": _safe_next(request.query_params.get("next"))}
    return RedirectResponse(idp.authorize_url(public_url(request) + "/auth/callback", state,
                                              challenge.decode()), status_code=303)


async def callback(request: Request):
    idp = request.app.state.idp
    pending = request.session.pop("signin", None)
    q = request.query_params
    if idp is None or not pending or not q.get("state") \
            or not secrets.compare_digest(q["state"], pending["state"]):
        return PlainTextResponse("Sign-in expired or was started elsewhere. Try again.", 400)
    if "error" in q or "code" not in q:
        return RedirectResponse("/signin", status_code=303)
    try:
        who = await idp.exchange(q["code"], public_url(request) + "/auth/callback", pending["verifier"])
    except SignInFailed as e:
        return PlainTextResponse(str(e), 502)
    if not who.email_verified:
        return PlainTextResponse("Your email address is not verified yet.", 403)
    conn = db.connect(request.app.state.db_path)
    try:
        user = store.sign_in(conn, external_id=who.external_id, email=who.email, name=who.name,
                             now=request.app.state.now())
    finally:
        conn.close()
    request.session.clear()
    request.session["uid"] = user.id
    return RedirectResponse(pending["next"], status_code=303)


async def sign_out(request: Request):
    request.session.clear()
    return RedirectResponse("/signin", status_code=303)


routes = [
    Route("/auth/start", start, methods=["GET"]),
    Route("/auth/callback", callback, methods=["GET"]),
    Route("/signout", sign_out, methods=["POST"]),
]


# -------------------------------------------------------------------- middleware



class SameOrigin:
    """Refuse state-changing requests from other sites. Session cookies are SameSite=Lax
    already; this also covers browsers that send an Origin but ignore SameSite."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] not in ("GET", "HEAD", "OPTIONS"):
            headers = dict(scope["headers"])
            origin = headers.get(b"origin")
            if origin and headers.get(b"cookie") and origin != b"null":
                host = headers.get(b"x-forwarded-host") or headers.get(b"host") or b""
                if origin.split(b"://", 1)[-1] != host.split(b",")[0].strip():
                    await PlainTextResponse("Cross-site request refused", 403)(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def unauthorized(request: Request) -> Response:
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "sign in first"}, status_code=401)
    return signin_redirect(request)
