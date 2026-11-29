"""Pages around the app: sign-in landing, account, privacy policy, terms."""
from __future__ import annotations

from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.routing import Route

from . import apikeys, auth, db, oauth, store
from .web import render


async def signin(request: Request):
    if not auth.enabled(request) or request.session.get("uid"):
        return RedirectResponse(auth._safe_next(request.query_params.get("next")), status_code=303)
    return render(request, "signin.html", next=auth._safe_next(request.query_params.get("next")))


def _account_page(request: Request, uid: int, *, new_key: str | None = None,
                  new_key_name: str = "", error: str | None = None, status_code: int = 200):
    db_path = request.app.state.db_path
    conn = db.connect(db_path)
    try:
        user = store.get_user(conn, uid)
    finally:
        conn.close()
    hosted = auth.enabled(request)
    return render(request, "account.html", status_code=status_code, user=user, hosted=hosted,
                  connected=oauth.connections(db_path, uid) if hosted else [],
                  keys=apikeys.list_for(db_path, uid) if hosted else [],
                  new_key=new_key, new_key_name=new_key_name, key_error=error)


async def account(request: Request):
    try:
        uid = auth.user_id(request)
    except auth.NotSignedIn:
        return auth.signin_redirect(request)
    return _account_page(request, uid)


async def key_create(request: Request):
    """Make an API key and show it on this one response; it is never shown again."""
    form = await request.form()
    try:
        uid = auth.user_id(request)
    except auth.NotSignedIn:
        return auth.signin_redirect(request)
    try:
        key, secret = apikeys.create(request.app.state.db_path, uid, form.get("name", ""),
                                     form.get("scope", "read"), request.app.state.now(),
                                     expires=form.get("expires", "90"))
    except store.StoreError as e:
        return _account_page(request, uid, error=str(e), status_code=400)
    response = _account_page(request, uid, new_key=secret, new_key_name=key.name)
    response.headers["Cache-Control"] = "no-store"
    return response


async def key_revoke(request: Request):
    try:
        uid = auth.user_id(request)
    except auth.NotSignedIn:
        return auth.signin_redirect(request)
    try:
        apikeys.revoke(request.app.state.db_path, uid, int(request.path_params["id"]))
    except (store.NotFound, ValueError):
        return RedirectResponse("/account?flash=No+such+key", status_code=303)
    return RedirectResponse("/account?flash=Key+revoked", status_code=303)


async def account_delete(request: Request):
    form = await request.form()
    try:
        uid = auth.user_id(request)
    except auth.NotSignedIn:
        return auth.signin_redirect(request)
    if not auth.enabled(request):
        return RedirectResponse("/account", status_code=303)
    if form.get("confirm") != "delete":
        return RedirectResponse("/account?flash=Type+delete+to+confirm", status_code=303)
    conn = db.connect(request.app.state.db_path)
    try:
        store.delete_user(conn, uid)
    finally:
        conn.close()
    request.session.clear()
    return RedirectResponse("/signin?flash=Your+account+and+all+its+data+are+deleted",
                            status_code=303)


async def privacy(request: Request):
    return render(request, "privacy.html")


async def terms(request: Request):
    return render(request, "terms.html")


async def docs(request: Request):
    return render(request, "docs.html")


routes = [
    Route("/signin", signin, methods=["GET"]),
    Route("/account", account, methods=["GET"]),
    Route("/account/delete", account_delete, methods=["POST"]),
    Route("/account/keys", key_create, methods=["POST"]),
    Route("/account/keys/{id}/revoke", key_revoke, methods=["POST"]),
    Route("/privacy", privacy, methods=["GET"]),
    Route("/terms", terms, methods=["GET"]),
    Route("/docs", docs, methods=["GET"]),
]
