"""Quest pages: the quest log at /, a quest, logging an update, the completion screen.

Same pattern as `web`: server-rendered forms with POST-redirect-GET. Changes that the task
pages already handle (objective status, subtasks, requirements) post to their /tasks routes
with a `next` back here.
"""
from __future__ import annotations

from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.routing import Route

from . import quests, store
from .store import Graph, StoreError
from .web import RECENT, _opt_int, _path_int, action, back, page, render


def _quest_options(g: Graph, exclude: set[int] = frozenset()) -> list[store.Task]:
    """Open quests to pick as a requirement, playable ones first."""
    cands = [t for t in g.tasks.values() if t.parent_id is None and t.is_open and t.id not in exclude]
    return sorted(cands, key=lambda t: (t.blocked, t.title.lower()))


def _quest_id(g: Graph, task_id: int) -> int:
    """The quest a task belongs to: itself if top-level, else its top ancestor."""
    anc = g.ancestors(task_id)
    return anc[-1] if anc else task_id


@page
async def quest_log(request: Request, conn):
    now = request.app.state.now()
    log = quests.quest_log(conn, now, store.ts(now - RECENT))
    return render(request, "quests.html", log=log, today=now.astimezone(request.app.state.tz))


@page
async def quest_new(request: Request, conn):
    g = Graph.load(conn)
    arc = request.query_params.get("arc", "side")
    return render(request, "quest_new.html", arc=arc if arc in store.ARCS else "side",
                  options=_quest_options(g))


@action("/quests/new")
async def quest_create(request, conn, form):
    requires = _opt_int(form.get("requires"))
    tid = quests.start_quest(
        conn, request.app.state.now(), form.get("title", ""), kind=form.get("arc", "side"),
        notes=form.get("notes", ""), objectives=(form.get("objectives") or "").splitlines(),
        requires=[requires] if requires is not None else [], track=form.get("track") == "1")
    return RedirectResponse(f"/quests/{tid}", status_code=303)


@page
async def quest_detail(request: Request, conn):
    tid = _path_int(request)
    g = Graph.load(conn)
    t = g.get(tid)
    qid = _quest_id(g, tid)
    if qid != tid:
        return RedirectResponse(f"/quests/{qid}", status_code=303)
    q = quests.quest(g, t, store.latest_updates(conn).get(tid), request.app.state.now())
    excluded = {tid, *t.blocked_by}
    return render(
        request, "quest.html", q=q, t=t, g=g, journal=quests.journal(conn, g, t),
        requires=[g.tasks[b] for b in t.blocked_by],
        inherited=[g.tasks[b] for b in t.inherited_blockers],
        unlocks=[g.tasks[d] for d in t.blocks],
        options=_quest_options(g, excluded),
    )


@action()
async def quest_edit(request, conn, form):
    tid = _path_int(request)
    quests.edit_quest(conn, request.app.state.now(), tid, title=form.get("title"),
                      notes=form.get("notes"), kind=form.get("arc") or None)
    return back(form, f"/quests/{tid}", flash="Saved")


@page
async def update_form(request: Request, conn):
    tid = _path_int(request)
    g = Graph.load(conn)
    t = g.get(tid)
    last = store.latest_updates(conn).get(tid)
    return render(request, "quest_update.html", t=t, moves=store.MOVES,
                  picked=request.query_params.get("move") or (last.move if last else "note"))


@action()
async def update_create(request, conn, form):
    tid = _path_int(request)
    quests.log_update(conn, request.app.state.now(), tid, form.get("text", ""),
                      form.get("move", "note"))
    return back(form, f"/quests/{tid}")


@action()
async def update_delete(request, conn, form):
    tid = _path_int(request)
    quests.delete_update(conn, tid, _path_int(request, "update_id"))
    return back(form, f"/quests/{tid}", flash="Update deleted")


@action()
async def quest_advance(request, conn, form):
    """Finish the current objective; with none left, finish the quest."""
    tid = _path_int(request)
    g = Graph.load(conn)
    current = next((g.tasks[c] for c in g.get(tid).children if g.tasks[c].is_open), None)
    if quests.advance(conn, request.app.state.now(), tid) == "objective":
        return back(form, f"/quests/{tid}", flash=f"Objective done: {current.title}")
    return RedirectResponse(f"/quests/{tid}/complete", status_code=303)


@page
async def quest_complete(request: Request, conn):
    tid = _path_int(request)
    now = request.app.state.now()
    c = quests.completion(conn, tid, now)
    if c.quest.task.status != "done":
        return RedirectResponse(f"/quests/{tid}", status_code=303)
    return render(request, "quest_complete.html", c=c,
                  player=quests.player(Graph.load(conn), now))


@action()
async def quest_track(request, conn, form):
    tid = _path_int(request)
    quests.track_quest(conn, request.app.state.now(), None if form.get("op") == "untrack" else tid)
    return back(form, f"/quests/{tid}")


@action()
async def quest_delete(request, conn, form):
    title = quests.delete_quest(conn, _path_int(request))
    return back({"next": "/"}, "/", flash=f"Deleted “{title}”")


@action()
async def quest_status(request, conn, form):
    """Drop or reopen a quest."""
    tid = _path_int(request)
    op = {"drop": quests.drop_quest, "reopen": quests.reopen_quest}.get(form.get("op", ""))
    if op is None:
        raise StoreError("unknown operation")
    op(conn, request.app.state.now(), tid)
    return back(form, f"/quests/{tid}")


@action()
async def objective_add(request, conn, form):
    tid = _path_int(request)
    quests.add_objective(conn, request.app.state.now(), tid, form.get("title", ""))
    return back(form, f"/quests/{tid}")


@action()
async def objective_set(request, conn, form):
    tid = _path_int(request)
    quests.set_objective(conn, request.app.state.now(), tid, _path_int(request, "objective_id"),
                         form.get("state", ""))
    return back(form, f"/quests/{tid}")


@action()
async def requirement(request, conn, form):
    tid = _path_int(request)
    other = _opt_int(form.get("required_id"))
    if other is None:
        raise StoreError("pick a quest first")
    if form.get("op") == "remove":
        quests.remove_requirement(conn, request.app.state.now(), tid, other)
    else:
        quests.add_requirement(conn, request.app.state.now(), tid, other)
    return back(form, f"/quests/{tid}")


routes = [
    Route("/", quest_log),
    Route("/quests/new", quest_new, methods=["GET"]),
    Route("/quests", quest_create, methods=["POST"]),
    Route("/quests/{id}", quest_detail, methods=["GET"]),
    Route("/quests/{id}", quest_edit, methods=["POST"]),
    Route("/quests/{id}/update", update_form, methods=["GET"]),
    Route("/quests/{id}/updates", update_create, methods=["POST"]),
    Route("/quests/{id}/updates/{update_id}/delete", update_delete, methods=["POST"]),
    Route("/quests/{id}/status", quest_status, methods=["POST"]),
    Route("/quests/{id}/objectives", objective_add, methods=["POST"]),
    Route("/quests/{id}/objectives/{objective_id}", objective_set, methods=["POST"]),
    Route("/quests/{id}/requirements", requirement, methods=["POST"]),
    Route("/quests/{id}/advance", quest_advance, methods=["POST"]),
    Route("/quests/{id}/complete", quest_complete, methods=["GET"]),
    Route("/quests/{id}/track", quest_track, methods=["POST"]),
    Route("/quests/{id}/delete", quest_delete, methods=["POST"]),
]
