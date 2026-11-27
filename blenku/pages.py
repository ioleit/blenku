"""Pages around the app: sign-in landing, account, privacy policy, terms."""
from __future__ import annotations

from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.routing import Route

from . import auth, db, oauth, store
from .web import render


async def signin(request: Request):
    if not auth.enabled(request) or request.session.get("uid"):
        return RedirectResponse(auth._safe_next(request.query_params.get("next")), status_code=303)
    return render(request, "signin.html", next=auth._safe_next(request.query_params.get("next")))


async def account(request: Request):
    try:
        uid = auth.user_id(request)
    except auth.NotSignedIn:
        return auth.signin_redirect(request)
    conn = db.connect(request.app.state.db_path)
    try:
        user = store.get_user(conn, uid)
    finally:
        conn.close()
    connected = oauth.connections(request.app.state.db_path, uid) if auth.enabled(request) else []
    return render(request, "account.html", user=user, hosted=auth.enabled(request),
                  connected=connected)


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
    Route("/privacy", privacy, methods=["GET"]),
    Route("/terms", terms, methods=["GET"]),
    Route("/docs", docs, methods=["GET"]),
]
