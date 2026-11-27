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
from .web import RECENT, _opt_int, _path_int, _sorted_for_picking, action, back, page, render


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
                  options=_sorted_for_picking(g))


@action("/quests/new")
async def quest_create(request, conn, form):
    now = request.app.state.now()
    tid = store.create_task(conn, form.get("title", ""), now=now, arc=form.get("arc", "side"),
                            notes=form.get("notes", ""))
    if (form.get("objectives") or "").strip():
        store.bulk_add(conn, form["objectives"], now=now, parent_id=tid)
    requires = _opt_int(form.get("requires"))
    if requires is not None:
        store.add_blocker(conn, requires, tid, now=now)
    if form.get("track") == "1":
        store.track(conn, tid, now=now)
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
    excluded = {tid, *g.descendants(tid), *t.blocked_by}
    return render(
        request, "quest.html", q=q, t=t, g=g, journal=quests.journal(conn, g, t),
        requires=[g.tasks[b] for b in t.blocked_by],
        inherited=[g.tasks[b] for b in t.inherited_blockers],
        unlocks=[g.tasks[d] for d in t.blocks],
        options=_sorted_for_picking(g, excluded),
    )


@action()
async def quest_edit(request, conn, form):
    tid = _path_int(request)
    store.update_task(conn, tid, now=request.app.state.now(), title=form.get("title"),
                      notes=form.get("notes"), arc=form.get("arc") or None)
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
    store.add_update(conn, tid, form.get("text", ""), now=request.app.state.now(),
                     move=form.get("move", "note"))
    return back(form, f"/quests/{tid}")


@action()
async def update_delete(request, conn, form):
    tid = _path_int(request)
    store.delete_update(conn, tid, _path_int(request, "update_id"))
    return back(form, f"/quests/{tid}", flash="Update deleted")


@action()
async def quest_advance(request, conn, form):
    """Finish the current objective; with none left, finish the quest."""
    tid = _path_int(request)
    now = request.app.state.now()
    g = Graph.load(conn)
    t = g.get(tid)
    current = next((g.tasks[c] for c in t.children if g.tasks[c].is_open), None)
    if current is not None:
        store.update_task(conn, current.id, now=now, status="done")
        return back(form, f"/quests/{tid}", flash=f"Objective done: {current.title}")
    if t.blocked:
        raise StoreError("this quest is still locked")
    store.update_task(conn, tid, now=now, status="done")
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
    if form.get("op") == "untrack":
        store.untrack(conn, tid)
    else:
        store.track(conn, tid, now=request.app.state.now())
    return back(form, f"/quests/{tid}")


@action()
async def quest_delete(request, conn, form):
    tid = _path_int(request)
    title = Graph.load(conn).get(tid).title
    store.delete_task(conn, tid)
    return back({"next": "/"}, "/", flash=f"Deleted “{title}”")


routes = [
    Route("/", quest_log),
    Route("/quests/new", quest_new, methods=["GET"]),
    Route("/quests", quest_create, methods=["POST"]),
    Route("/quests/{id}", quest_detail, methods=["GET"]),
    Route("/quests/{id}", quest_edit, methods=["POST"]),
    Route("/quests/{id}/update", update_form, methods=["GET"]),
    Route("/quests/{id}/updates", update_create, methods=["POST"]),
    Route("/quests/{id}/updates/{update_id}/delete", update_delete, methods=["POST"]),
    Route("/quests/{id}/advance", quest_advance, methods=["POST"]),
    Route("/quests/{id}/complete", quest_complete, methods=["GET"]),
    Route("/quests/{id}/track", quest_track, methods=["POST"]),
    Route("/quests/{id}/delete", quest_delete, methods=["POST"]),
]
