"""JSON API under /api, for agents, scripts and future clients.

Times are UTC strings (YYYY-MM-DDTHH:MM:SSZ); ISO 8601 with an offset is accepted on input.
Errors come back as {"error": "..."} with status 400 (refused) or 404 (not found).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from functools import wraps

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import auth, db, store
from .store import Graph, NotFound, StoreError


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


def _time(value, name: str) -> datetime:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise StoreError(f"{name} is not an ISO 8601 time") from None
    if dt.tzinfo is None:
        raise StoreError(f"{name} needs a timezone offset or Z")
    return dt


def _task_json(conn, task_id: int) -> dict:
    return Graph.load(conn).get(task_id).to_dict()


async def health(request):
    conn = db.connect(request.app.state.db_path)
    try:
        conn.execute("SELECT 1")
    finally:
        conn.close()
    return JSONResponse({"ok": True})


@endpoint
async def list_tasks(request, conn):
    g = Graph.load(conn)
    q = request.query_params
    tasks = list(g.tasks.values())
    if "status" in q:
        wanted = set(q["status"].split(","))
        tasks = [t for t in tasks if t.status in wanted]
    if "state" in q:
        wanted = set(q["state"].split(","))
        tasks = [t for t in tasks if t.state in wanted]
    if q.get("ready") in ("1", "true"):
        tasks = [t for t in tasks if t.ready]
    if "q" in q:
        needle = q["q"].lower()
        tasks = [t for t in tasks if needle in t.title.lower() or needle in t.notes.lower()]
    return JSONResponse({"tasks": [t.to_dict() for t in tasks]})


@endpoint
async def create_task(request, conn):
    b = await _body(request)
    tid = store.create_task(
        conn, b.get("title", ""), now=request.app.state.now(), notes=b.get("notes", ""),
        status=b.get("status", "todo"),
        parent_id=_int(b["parent_id"], "parent_id") if b.get("parent_id") is not None else None,
        extra=b.get("extra"), arc=b.get("arc", "side"),
    )
    return JSONResponse(_task_json(conn, tid), status_code=201)


@endpoint
async def bulk_create(request, conn):
    b = await _body(request)
    ids = store.bulk_add(
        conn, b.get("text", ""), now=request.app.state.now(),
        parent_id=_int(b["parent_id"], "parent_id") if b.get("parent_id") is not None else None,
        block_id=_int(b["block_id"], "block_id") if b.get("block_id") is not None else None,
    )
    return JSONResponse({"ids": ids}, status_code=201)


@endpoint
async def get_task(request, conn):
    tid = _int(request.path_params["id"], "id")
    data = _task_json(conn, tid)
    data["history"] = store.task_history(conn, tid)
    data["time_blocks"] = [b.id for b in store.blocks_for_task(conn, tid)]
    return JSONResponse(data)


@endpoint
async def patch_task(request, conn):
    tid = _int(request.path_params["id"], "id")
    b = await _body(request)
    now = request.app.state.now()
    store.update_task(
        conn, tid, now=now, title=b.get("title"), notes=b.get("notes"),
        status=b.get("status"), extra=b.get("extra"), arc=b.get("arc"),
    )
    if "tracked" in b:
        if b["tracked"]:
            store.track(conn, tid, now=now)
        else:
            store.untrack(conn, tid)
    if "parent_id" in b:
        parent = b["parent_id"]
        store.set_parent(conn, tid, _int(parent, "parent_id") if parent is not None else None, now=now)
    return JSONResponse(_task_json(conn, tid))


@endpoint
async def list_updates(request, conn):
    tid = _int(request.path_params["id"], "id")
    Graph.load(conn).get(tid)
    return JSONResponse({"updates": [u.to_dict() for u in store.list_updates(conn, tid)]})


@endpoint
async def create_update(request, conn):
    tid = _int(request.path_params["id"], "id")
    b = await _body(request)
    uid = store.add_update(conn, tid, b.get("text", ""), now=request.app.state.now(),
                           move=b.get("move", "note"))
    u = next(u for u in store.list_updates(conn, tid) if u.id == uid)
    return JSONResponse(u.to_dict(), status_code=201)


@endpoint
async def delete_task(request, conn):
    store.delete_task(conn, _int(request.path_params["id"], "id"))
    return Response(status_code=204)


@endpoint
async def add_edge(request, conn):
    b = await _body(request)
    store.add_edge(conn, _int(b.get("src"), "src"), _int(b.get("dst"), "dst"),
                   str(b.get("kind")), now=request.app.state.now())
    return JSONResponse({"ok": True}, status_code=201)


@endpoint
async def remove_edge(request, conn):
    b = await _body(request)
    store.remove_edge(conn, _int(b.get("src"), "src"), _int(b.get("dst"), "dst"),
                      str(b.get("kind")), now=request.app.state.now())
    return Response(status_code=204)


@endpoint
async def list_blocks(request, conn):
    now = request.app.state.now()
    blocks = store.list_blocks(conn)
    if "state" in request.query_params:
        wanted = set(request.query_params["state"].split(","))
        blocks = [b for b in blocks if b.state(now) in wanted]
    return JSONResponse({"time_blocks": [b.to_dict(now) for b in blocks]})


@endpoint
async def create_block(request, conn):
    b = await _body(request)
    now = request.app.state.now()
    starts = _time(b["starts_at"], "starts_at") if b.get("starts_at") else now
    if b.get("ends_at"):
        ends = _time(b["ends_at"], "ends_at")
    elif b.get("minutes") is not None:
        ends = starts + timedelta(minutes=_int(b["minutes"], "minutes"))
    else:
        raise StoreError("give ends_at or minutes")
    bid = store.create_block(conn, starts_at=starts, ends_at=ends, now=now,
                             title=b.get("title", ""), notes=b.get("notes", ""))
    for tid in b.get("task_ids", []):
        store.add_to_block(conn, bid, _int(tid, "task_ids[]"), now=now)
    return JSONResponse(store.get_block(conn, bid).to_dict(now), status_code=201)


@endpoint
async def get_block(request, conn):
    now = request.app.state.now()
    blk = store.get_block(conn, _int(request.path_params["id"], "id"))
    data = blk.to_dict(now)
    g = Graph.load(conn)
    data["tasks"] = [g.get(t).to_dict() for t in blk.task_ids]
    data["closed_during"] = store.closed_during(conn, blk)
    return JSONResponse(json.loads(json.dumps(data)))  # int keys -> strings, explicitly


@endpoint
async def patch_block(request, conn):
    bid = _int(request.path_params["id"], "id")
    b = await _body(request)
    store.update_block(
        conn, bid, title=b.get("title"), notes=b.get("notes"),
        starts_at=_time(b["starts_at"], "starts_at") if b.get("starts_at") else None,
        ends_at=_time(b["ends_at"], "ends_at") if b.get("ends_at") else None,
    )
    return JSONResponse(store.get_block(conn, bid).to_dict(request.app.state.now()))


@endpoint
async def end_block(request, conn):
    bid = _int(request.path_params["id"], "id")
    store.end_block(conn, bid, now=request.app.state.now())
    return JSONResponse(store.get_block(conn, bid).to_dict(request.app.state.now()))


@endpoint
async def delete_block(request, conn):
    store.delete_block(conn, _int(request.path_params["id"], "id"))
    return Response(status_code=204)


@endpoint
async def add_block_task(request, conn):
    bid = _int(request.path_params["id"], "id")
    b = await _body(request)
    store.add_to_block(conn, bid, _int(b.get("task_id"), "task_id"), now=request.app.state.now())
    return JSONResponse(store.get_block(conn, bid).to_dict(request.app.state.now()), status_code=201)


@endpoint
async def remove_block_task(request, conn):
    store.remove_from_block(conn, _int(request.path_params["id"], "id"),
                            _int(request.path_params["task_id"], "task_id"))
    return Response(status_code=204)


routes = [
    Route("/health", health),
    Route("/tasks", list_tasks, methods=["GET"]),
    Route("/tasks", create_task, methods=["POST"]),
    Route("/tasks/bulk", bulk_create, methods=["POST"]),
    Route("/tasks/{id}", get_task, methods=["GET"]),
    Route("/tasks/{id}", patch_task, methods=["PATCH"]),
    Route("/tasks/{id}", delete_task, methods=["DELETE"]),
    Route("/tasks/{id}/updates", list_updates, methods=["GET"]),
    Route("/tasks/{id}/updates", create_update, methods=["POST"]),
    Route("/edges", add_edge, methods=["POST"]),
    Route("/edges", remove_edge, methods=["DELETE"]),
    Route("/time-blocks", list_blocks, methods=["GET"]),
    Route("/time-blocks", create_block, methods=["POST"]),
    Route("/time-blocks/{id}", get_block, methods=["GET"]),
    Route("/time-blocks/{id}", patch_block, methods=["PATCH"]),
    Route("/time-blocks/{id}", delete_block, methods=["DELETE"]),
    Route("/time-blocks/{id}/end", end_block, methods=["POST"]),
    Route("/time-blocks/{id}/tasks", add_block_task, methods=["POST"]),
    Route("/time-blocks/{id}/tasks/{task_id}", remove_block_task, methods=["DELETE"]),
]
