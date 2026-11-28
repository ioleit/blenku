"""JSON API under /api: the quest log, for assistants and scripts.

It speaks the same model as the pages and the MCP tools (`quests`): quests (story or side),
objectives, requirements, updates with a next move, tracking. Callers authenticate with a
session cookie, a personal API key or a connector access token (`Authorization: Bearer`).
Times are UTC (YYYY-MM-DDTHH:MM:SSZ). Errors: {"error": "..."} with 400, 401, 403 or 404.
The full description is at /api/openapi.json.
"""
from __future__ import annotations

import json
from functools import wraps

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import auth, db, openapi, quests
from .store import NotFound, StoreError


def endpoint(fn):
    @wraps(fn)
    async def wrapper(request: Request):
        try:
            conn = auth.connect(request)
        except auth.NotSignedIn:
            return auth.unauthorized(request)
        try:
            return await fn(request, conn)
        except NotFound as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        except StoreError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        finally:
            conn.close()
    return wrapper


async def _body(request: Request) -> dict:
    try:
        data = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise StoreError("body is not valid JSON") from None
    if not isinstance(data, dict):
        raise StoreError("body must be a JSON object")
    return data


def _int(value, name: str) -> int:
    if isinstance(value, bool):
        raise StoreError(f"{name} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise StoreError(f"{name} must be an integer") from None


def _id(request: Request, name: str = "id") -> int:
    return _int(request.path_params[name], name)


def _now(request: Request):
    return request.app.state.now()


def _quest(request, conn, qid: int, status: int = 200) -> JSONResponse:
    return JSONResponse(quests.quest_json(conn, _now(request), qid), status_code=status)


def _strs(value, name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise StoreError(f"{name} must be a list of strings")
    return value


async def health(request):
    conn = db.connect(request.app.state.db_path)
    try:
        conn.execute("SELECT 1")
    finally:
        conn.close()
    return JSONResponse({"ok": True})


async def spec(request):
    return JSONResponse(openapi.spec(auth.public_url(request)))


@endpoint
async def list_quests(request, conn):
    return JSONResponse(quests.log_json(conn, _now(request), request.query_params.get("section", "open")))


@endpoint
async def start_quest(request, conn):
    b = await _body(request)
    qid = quests.start_quest(
        conn, _now(request), b.get("title", ""), kind=b.get("kind", "side"), notes=b.get("notes", ""),
        objectives=_strs(b.get("objectives"), "objectives"),
        requires=[_int(r, "requires") for r in b.get("requires") or []],
        track=bool(b.get("track")))
    return _quest(request, conn, qid, 201)


@endpoint
async def get_quest(request, conn):
    return _quest(request, conn, _id(request))


@endpoint
async def edit_quest(request, conn):
    qid, b = _id(request), await _body(request)
    quests.edit_quest(conn, _now(request), qid, title=b.get("title"), notes=b.get("notes"),
                      kind=b.get("kind"))
    if "tracked" in b:
        if b["tracked"]:
            quests.track_quest(conn, _now(request), qid)
        else:
            q = quests.quest_json(conn, _now(request), qid)
            if q["tracked"]:
                quests.track_quest(conn, _now(request), None)
    return _quest(request, conn, qid)


@endpoint
async def delete_quest(request, conn):
    qid = _id(request)
    title = quests.delete_quest(conn, qid)
    return JSONResponse({"deleted": {"id": qid, "title": title}})


def _action(fn):
    @endpoint
    async def handler(request, conn):
        qid = _id(request)
        fn(conn, _now(request), qid)
        return _quest(request, conn, qid)
    return handler


@endpoint
async def advance(request, conn):
    qid = _id(request)
    finished = quests.advance(conn, _now(request), qid)
    return JSONResponse({"finished": finished, "quest": quests.quest_json(conn, _now(request), qid)})


@endpoint
async def log_update(request, conn):
    qid, b = _id(request), await _body(request)
    quests.log_update(conn, _now(request), qid, b.get("text", ""), b.get("next_move", "note"))
    return _quest(request, conn, qid, 201)


@endpoint
async def delete_update(request, conn):
    qid = _id(request)
    quests.delete_update(conn, qid, _id(request, "update_id"))
    return _quest(request, conn, qid)


@endpoint
async def add_objective(request, conn):
    qid, b = _id(request), await _body(request)
    quests.add_objective(conn, _now(request), qid, b.get("title", ""))
    return _quest(request, conn, qid, 201)


@endpoint
async def edit_objective(request, conn):
    qid, oid, b = _id(request), _id(request, "objective_id"), await _body(request)
    if b.get("title") is not None:
        quests.edit_objective(conn, _now(request), qid, oid, b["title"])
    if b.get("state") is not None:
        quests.set_objective(conn, _now(request), qid, oid, b["state"])
    return _quest(request, conn, qid)


@endpoint
async def delete_objective(request, conn):
    qid = _id(request)
    quests.delete_objective(conn, qid, _id(request, "objective_id"))
    return _quest(request, conn, qid)


@endpoint
async def add_requirement(request, conn):
    qid = _id(request)
    quests.add_requirement(conn, _now(request), qid, _id(request, "required_id"))
    return _quest(request, conn, qid)


@endpoint
async def remove_requirement(request, conn):
    qid = _id(request)
    quests.remove_requirement(conn, _now(request), qid, _id(request, "required_id"))
    return _quest(request, conn, qid)


routes = [
    Route("/health", health),
    Route("/openapi.json", spec),
    Route("/quests", list_quests, methods=["GET"]),
    Route("/quests", start_quest, methods=["POST"]),
    Route("/quests/{id}", get_quest, methods=["GET"]),
    Route("/quests/{id}", edit_quest, methods=["PATCH"]),
    Route("/quests/{id}", delete_quest, methods=["DELETE"]),
    Route("/quests/{id}/advance", advance, methods=["POST"]),
    Route("/quests/{id}/complete", _action(quests.complete_quest), methods=["POST"]),
    Route("/quests/{id}/drop", _action(quests.drop_quest), methods=["POST"]),
    Route("/quests/{id}/reopen", _action(quests.reopen_quest), methods=["POST"]),
    Route("/quests/{id}/updates", log_update, methods=["POST"]),
    Route("/quests/{id}/updates/{update_id}", delete_update, methods=["DELETE"]),
    Route("/quests/{id}/objectives", add_objective, methods=["POST"]),
    Route("/quests/{id}/objectives/{objective_id}", edit_objective, methods=["PATCH"]),
    Route("/quests/{id}/objectives/{objective_id}", delete_objective, methods=["DELETE"]),
    Route("/quests/{id}/requirements/{required_id}", add_requirement, methods=["PUT"]),
    Route("/quests/{id}/requirements/{required_id}", remove_requirement, methods=["DELETE"]),
]
