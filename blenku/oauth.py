"""OAuth authorization server for the MCP connector, stored in SQLite.

The MCP SDK serves the endpoints (metadata, /register, /authorize, /token, /revoke) and calls
this provider. /authorize sends the person to our consent page; they sign in
there if needed and allow the client, which creates an authorization code for their user.

Clients register dynamically (Claude does). Codes and tokens are random and stored only as
SHA-256 hashes. Refresh tokens rotate on use; a used refresh token is gone, so presenting it
again gets `invalid_grant`. Revoking any token of a grant revokes the whole grant.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.routing import Route

from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, RefreshToken, TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken

from . import auth, db, store
from .web import render

SCOPE = "quests"
REQUEST_TTL = 15 * 60
CODE_TTL = 5 * 60
ACCESS_TTL = 60 * 60
REFRESH_TTL = 90 * 24 * 60 * 60
LOOPBACK = {"localhost", "127.0.0.1", "[::1]", "::1"}


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _now_ts() -> str:
    return datetime.now(timezone.utc).strftime(store.TS_FORMAT)


class Client(OAuthClientInformationFull):
    """A registered client. Loopback redirect URIs match on any port (RFC 8252 §7.3):
    Claude Code listens on a new port each time."""

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is not None and self.redirect_uris:
            asked = urlsplit(str(redirect_uri))
            if asked.scheme == "http" and asked.hostname in LOOPBACK:
                for uri in self.redirect_uris:
                    reg = urlsplit(str(uri))
                    if (reg.scheme, reg.hostname, reg.path) == ("http", asked.hostname, asked.path):
                        return redirect_uri
                raise InvalidRedirectUriError(f"Redirect URI '{redirect_uri}' not registered for client")
        return super().validate_redirect_uri(redirect_uri)


class Provider:
    """OAuthAuthorizationServerProvider backed by the app's database."""

    def __init__(self, db_path, base_url: str):
        self.db_path = db_path
        self.base_url = base_url
        self.resource = base_url + "/mcp"

    def _conn(self):
        return db.connect(self.db_path)

    def _sweep(self, conn) -> None:
        now = time.time()
        conn.execute("DELETE FROM oauth_requests WHERE expires_at < ?", (now,))
        conn.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (now,))
        conn.execute("DELETE FROM oauth_tokens WHERE expires_at IS NOT NULL AND expires_at < ?", (int(now),))

    # ------------------------------------------------------------------ clients

    async def get_client(self, client_id: str) -> Client | None:
        conn = self._conn()
        try:
            row = conn.execute("SELECT info FROM oauth_clients WHERE client_id = ?", (client_id,)).fetchone()
        finally:
            conn.close()
        return Client.model_validate_json(row["info"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO oauth_clients (client_id, info, created_at) VALUES (?, ?, ?)",
                    (client_info.client_id, client_info.model_dump_json(), _now_ts()))
        finally:
            conn.close()

    # -------------------------------------------------------------- authorization

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        rid = secrets.token_urlsafe(24)
        conn = self._conn()
        try:
            with conn:
                self._sweep(conn)
                conn.execute(
                    "INSERT INTO oauth_requests (id, client_id, params, expires_at) VALUES (?, ?, ?, ?)",
                    (rid, client.client_id, params.model_dump_json(), time.time() + REQUEST_TTL))
        finally:
            conn.close()
        return f"{self.base_url}/oauth/consent?request={rid}"

    def pending(self, rid: str) -> tuple[Client, AuthorizationParams] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT r.params, c.info FROM oauth_requests r JOIN oauth_clients c USING (client_id)"
                " WHERE r.id = ? AND r.expires_at >= ?", (rid, time.time())).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return Client.model_validate_json(row["info"]), AuthorizationParams.model_validate_json(row["params"])

    def approve(self, rid: str, user_id: int) -> str:
        """Turn a pending request into a code for `user_id`; returns the client redirect."""
        found = self.pending(rid)
        if found is None:
            raise LookupError("expired")
        client, params = found
        code = secrets.token_urlsafe(32)
        data = AuthorizationCode(
            code="", scopes=params.scopes or [SCOPE], expires_at=time.time() + CODE_TTL,
            client_id=client.client_id, code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource, subject=str(user_id),
        )
        conn = self._conn()
        try:
            with conn:
                conn.execute("DELETE FROM oauth_requests WHERE id = ?", (rid,))
                conn.execute(
                    "INSERT INTO oauth_codes (code_hash, client_id, user_id, data, expires_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (_hash(code), client.client_id, user_id, data.model_dump_json(), data.expires_at))
        finally:
            conn.close()
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    def deny(self, rid: str) -> str | None:
        found = self.pending(rid)
        conn = self._conn()
        try:
            with conn:
                conn.execute("DELETE FROM oauth_requests WHERE id = ?", (rid,))
        finally:
            conn.close()
        if found is None:
            return None
        _, params = found
        return construct_redirect_uri(str(params.redirect_uri), error="access_denied",
                                      state=params.state)

    async def load_authorization_code(self, client, authorization_code: str) -> AuthorizationCode | None:
        conn = self._conn()
        try:
            row = conn.execute("SELECT data, client_id FROM oauth_codes WHERE code_hash = ?",
                               (_hash(authorization_code),)).fetchone()
        finally:
            conn.close()
        if row is None or row["client_id"] != client.client_id:
            return None
        code = AuthorizationCode.model_validate_json(row["data"])
        code.code = authorization_code
        return code

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        conn = self._conn()
        try:
            with conn:
                gone = conn.execute("DELETE FROM oauth_codes WHERE code_hash = ?",
                                    (_hash(authorization_code.code),)).rowcount
                if not gone:
                    raise TokenError("invalid_grant", "authorization code already used")
                return self._issue(conn, client.client_id, int(authorization_code.subject),
                                   authorization_code.scopes, authorization_code.resource,
                                   secrets.token_urlsafe(16))
        finally:
            conn.close()

    def _issue(self, conn, client_id: str, user_id: int, scopes: list[str], resource: str | None,
               grant_id: str) -> OAuthToken:
        self._sweep(conn)
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        for token, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
            conn.execute(
                "INSERT INTO oauth_tokens (token_hash, kind, grant_id, client_id, user_id, scopes,"
                " resource, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_hash(token), kind, grant_id, client_id, user_id, " ".join(scopes), resource,
                 now + ttl, _now_ts()))
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          refresh_token=refresh, scope=" ".join(scopes))

    def _token_row(self, token: str, kind: str):
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT * FROM oauth_tokens WHERE token_hash = ? AND kind = ? AND expires_at >= ?",
                (_hash(token), kind, int(time.time()))).fetchone()
        finally:
            conn.close()

    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        row = self._token_row(refresh_token, "refresh")
        if row is None or row["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=row["client_id"],
                            scopes=row["scopes"].split(), expires_at=row["expires_at"],
                            resource=row["resource"], subject=str(row["user_id"]))

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        conn = self._conn()
        try:
            with conn:
                row = conn.execute("SELECT grant_id FROM oauth_tokens WHERE token_hash = ? AND kind = 'refresh'",
                                   (_hash(refresh_token.token),)).fetchone()
                if row is None:
                    raise TokenError("invalid_grant", "refresh token is no longer valid")
                conn.execute("DELETE FROM oauth_tokens WHERE token_hash = ?", (_hash(refresh_token.token),))
                return self._issue(conn, client.client_id, int(refresh_token.subject),
                                   scopes or refresh_token.scopes, refresh_token.resource,
                                   row["grant_id"])
        finally:
            conn.close()

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self._token_row(token, "access")
        if row is None:
            return None
        if row["resource"] and row["resource"].rstrip("/") != self.resource:
            return None  # issued for another resource
        return AccessToken(token=token, client_id=row["client_id"], scopes=row["scopes"].split(),
                           expires_at=row["expires_at"], resource=row["resource"],
                           subject=str(row["user_id"]))

    async def revoke_token(self, token) -> None:
        conn = self._conn()
        try:
            with conn:
                row = conn.execute("SELECT grant_id FROM oauth_tokens WHERE token_hash = ?",
                                   (_hash(token.token),)).fetchone()
                if row:
                    conn.execute("DELETE FROM oauth_tokens WHERE grant_id = ?", (row["grant_id"],))
        finally:
            conn.close()

    async def exchange_identity_assertion(self, client, params) -> OAuthToken:
        raise TokenError("unsupported_grant_type", "not supported")


# ---------------------------------------------------------------- consent page


def _provider(request: Request) -> Provider:
    return request.app.state.oauth


async def consent(request: Request):
    provider = _provider(request)
    rid = request.query_params.get("request", "")
    try:
        uid = auth.user_id(request)
    except auth.NotSignedIn:
        return auth.signin_redirect(request)
    found = provider.pending(rid) if provider else None
    if found is None:
        return render(request, "error.html", status_code=400,
                      message="This connection request has expired. Start connecting again from Claude.")
    client, params = found
    conn = db.connect(request.app.state.db_path)
    try:
        user = store.get_user(conn, uid)
    finally:
        conn.close()
    return render(request, "oauth_consent.html", client=client, rid=rid, user=user,
                  redirect_host=urlsplit(str(params.redirect_uri)).netloc)


async def consent_answer(request: Request):
    provider = _provider(request)
    form = await request.form()
    rid = form.get("request", "")
    try:
        uid = auth.user_id(request)
    except auth.NotSignedIn:
        return auth.signin_redirect(request)
    if form.get("answer") == "allow":
        try:
            url = provider.approve(rid, uid)
        except LookupError:
            return render(request, "error.html", status_code=400,
                          message="This connection request has expired. Start connecting again from Claude.")
    else:
        url = provider.deny(rid) or "/account"
    return RedirectResponse(url, status_code=303)


def connections(db_path, user_id: int) -> list[dict]:
    """Clients the user has allowed, with when they were last granted tokens."""
    conn = db.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT c.client_id, c.info, MAX(t.created_at) AS last FROM oauth_tokens t"
            " JOIN oauth_clients c USING (client_id) WHERE t.user_id = ? GROUP BY c.client_id"
            " ORDER BY last DESC", (user_id,)).fetchall()
    finally:
        conn.close()
    return [{"client_id": r["client_id"], "name": json.loads(r["info"]).get("client_name") or "An app",
             "last": r["last"]} for r in rows]


async def disconnect(request: Request):
    form = await request.form()
    try:
        uid = auth.user_id(request)
    except auth.NotSignedIn:
        return auth.signin_redirect(request)
    conn = db.connect(request.app.state.db_path)
    try:
        with conn:
            conn.execute("DELETE FROM oauth_tokens WHERE user_id = ? AND client_id = ?",
                         (uid, form.get("client_id", "")))
    finally:
        conn.close()
    return RedirectResponse("/account?flash=Disconnected", status_code=303)


routes = [
    Route("/oauth/consent", consent, methods=["GET"]),
    Route("/oauth/consent", consent_answer, methods=["POST"]),
    Route("/oauth/disconnect", disconnect, methods=["POST"]),
]
