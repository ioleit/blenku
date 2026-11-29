"""HTML pages. Server-rendered forms with POST-redirect-GET; no JavaScript is required.

Every form posts a `next` URL to come back to; refusals come back as a `flash` message.
Phone and laptop share the pages; `.wide-only` parts (reordering, bulk entry in the nav)
are hidden on narrow screens by CSS.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.routing import Route
from starlette.templating import Jinja2Templates

from . import auth, store
from .store import Graph, NotFound, StoreError, parse_ts

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

RECENT = timedelta(hours=2)  # closed tasks stay in open lists this long, so a mis-tap can be undone
PRESETS = {"1h": "1 hour", "2h": "2 hours", "4h": "4 hours", "today": "Rest of today"}


# ------------------------------------------------------------------ helpers


def _local(request: Request, s: str | None) -> datetime | None:
    return parse_ts(s).astimezone(request.app.state.tz) if s else None


def _fmt_time(request: Request, s: str | None, style: str = "short") -> str:
    dt = _local(request, s)
    if dt is None:
        return ""
    today = request.app.state.now().astimezone(request.app.state.tz).date()
    if style == "input":
        return dt.strftime("%Y-%m-%dT%H:%M")
    if style == "time":
        return dt.strftime("%H:%M")
    if style == "date":
        return dt.strftime("%d %b %Y")
    if dt.date() == today:
        return f"today {dt:%H:%M}"
    if dt.date() == today - timedelta(days=1):
        return f"yesterday {dt:%H:%M}"
    if dt.year == today.year:
        return dt.strftime("%a %d %b %H:%M")
    return dt.strftime("%d %b %Y %H:%M")


def _block_label(request: Request, b: store.TimeBlock) -> str:
    s, e = _local(request, b.starts_at), _local(request, b.ends_at)
    span = f"{_fmt_time(request, b.starts_at)}–{e:%H:%M}" if s.date() == e.date() else \
        f"{_fmt_time(request, b.starts_at)} – {_fmt_time(request, b.ends_at)}"
    return f"{b.title} · {span}" if b.title else span


def _remaining(request: Request, b: store.TimeBlock) -> str:
    left = parse_ts(b.ends_at) - request.app.state.now()
    mins = max(0, int(left.total_seconds() // 60))
    return f"{mins // 60}h {mins % 60:02d}m left" if mins >= 60 else f"{mins}m left"


def render(request: Request, name: str, status_code: int = 200, **ctx):
    ctx.update(
        flash=request.query_params.get("flash"),
        fmt=lambda s, style="short": _fmt_time(request, s, style),
        block_label=lambda b: _block_label(request, b),
        remaining=lambda b: _remaining(request, b),
        here=request.url.path + (f"?{request.url.query}" if request.url.query else ""),
        now=request.app.state.now(),
        base_url=auth.public_url(request),
        signed_in=auth.enabled(request) and request.session.get("uid") is not None,
        operator=request.app.state.operator,
        contact=request.app.state.contact,
    )
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def _safe_next(value: str | None, default: str) -> str:
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return default


def back(form, default: str, flash: str | None = None) -> RedirectResponse:
    url = _safe_next(form.get("next") if form else None, default)
    if flash:
        parts = urlsplit(url)
        query = "&".join(p for p in parts.query.split("&") if p and not p.startswith("flash="))
        query = (query + "&" if query else "") + "flash=" + quote(flash)
        url = urlunsplit(("", "", parts.path, query, parts.fragment))
    return RedirectResponse(url, status_code=303)


def _opt_int(value) -> int | None:
    value = (value or "").strip() if isinstance(value, str) else value
    if value in (None, ""):
        return None
    try:
        return int(value)
    except ValueError:
        raise StoreError(f"not a number: {value!r}") from None


def _path_int(request: Request, name: str = "id") -> int:
    try:
        return int(request.path_params[name])
    except ValueError:
        raise HTTPException(404) from None


def page(fn):
    """GET handler: opens a connection; NotFound becomes a 404 page."""
    @wraps(fn)
    async def wrapper(request: Request):
        try:
            conn = auth.connect(request)
        except auth.NotSignedIn:
            return auth.unauthorized(request)
        try:
            return await fn(request, conn)
        except NotFound as e:
            return render(request, "error.html", status_code=404, message=str(e))
        finally:
            conn.close()
    return wrapper


def action(default: str = "/"):
    """POST handler: opens a connection and parses the form; refusals are flashed."""
    def deco(fn):
        @wraps(fn)
        async def wrapper(request: Request):
            form = await request.form()
            try:
                conn = auth.connect(request)
            except auth.NotSignedIn:
                return auth.unauthorized(request)
            try:
                result = await fn(request, conn, form)
                return result if result is not None else back(form, default)
            except StoreError as e:
                return back(form, default, flash=str(e))
            finally:
                conn.close()
        return wrapper
    return deco


def _parse_local(request: Request, value: str, name: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise StoreError(f"{name}: not a date and time") from None
    return dt.replace(tzinfo=request.app.state.tz) if dt.tzinfo is None else dt


def preset_window(preset: str, now: datetime, tz) -> tuple[datetime, datetime]:
    if preset in ("1h", "2h", "4h"):
        return now, now + timedelta(hours=int(preset[:-1]))
    if preset == "today":
        local = now.astimezone(tz)
        end = datetime.combine(local.date() + timedelta(days=1), time(0), tz)
        return now, end
    raise StoreError(f"unknown preset {preset!r}")


def _sorted_for_picking(g: Graph, exclude: set[int] = frozenset()) -> list[store.Task]:
    """Open tasks for a picker: ready ones first, then the rest, each alphabetical."""
    cands = [t for t in g.tasks.values() if t.is_open and t.id not in exclude]
    return sorted(cands, key=lambda t: (not t.ready, t.title.lower()))


# -------------------------------------------------------------------- pages


def _recently_closed(request: Request):
    since = store.ts(request.app.state.now() - RECENT)
    return lambda t: not t.is_open and t.closed_at is not None and t.closed_at >= since


@page
async def home(request: Request, conn):
    now = request.app.state.now()
    g = Graph.load(conn)
    blocks = store.current_blocks(conn, now)
    in_block = {tid for b in blocks for tid in b.task_ids}
    doing = [t for t in g.tasks.values() if t.status == "doing" and t.id not in in_block]
    ready = [t for t in g.tasks.values() if t.ready and t.status == "todo" and t.id not in in_block]
    upcoming = [b for b in store.list_blocks(conn) if b.state(now) == "upcoming"][-3:]
    recent = _recently_closed(request)
    finished = sorted((t for t in g.tasks.values() if recent(t) and t.id not in in_block),
                      key=lambda t: t.closed_at, reverse=True)
    return render(
        request, "home.html", g=g, blocks=blocks, doing=doing, ready=ready[:30], finished=finished,
        ready_total=len(ready), upcoming=list(reversed(upcoming)), presets=PRESETS,
        pick=_sorted_for_picking(g, in_block),
    )


VIEWS = {
    "open": ("Open", lambda t: t.is_open),
    "ready": ("Ready", lambda t: t.ready),
    "doing": ("Doing", lambda t: t.status == "doing"),
    "blocked": ("Blocked", lambda t: t.is_open and t.blocked),
    "closed": ("Closed", lambda t: not t.is_open),
    "all": ("All", lambda t: True),
}


@page
async def task_list(request: Request, conn):
    g = Graph.load(conn)
    view = request.query_params.get("view", "open")
    if view not in VIEWS:
        view = "open"
    q = request.query_params.get("q", "").strip()
    pred = VIEWS[view][1]
    if view in ("open", "ready", "doing"):
        recent, base = _recently_closed(request), pred
        pred = lambda t: base(t) or recent(t)  # noqa: E731
    if q:
        needle = q.lower()
        match = lambda t: pred(t) and (needle in t.title.lower() or needle in t.notes.lower())  # noqa: E731
    else:
        match = pred
    if view in ("open", "all", "closed"):
        rows = g.tree(match)
        matched = {t.id for t in g.tasks.values() if match(t)}
    else:
        rows = [(t, 0) for t in g.tasks.values() if match(t)]
        matched = {t.id for t, _ in rows}
    return render(request, "tasks.html", g=g, rows=rows, matched=matched, view=view,
                  views=VIEWS, q=q, count=len(matched))


@action("/tasks")
async def task_create(request, conn, form):
    now = request.app.state.now()
    parent = _opt_int(form.get("parent_id"))
    tid = store.create_task(conn, form.get("title", ""), now=now, parent_id=parent)
    block = _opt_int(form.get("block_id"))
    if block is not None:
        store.add_to_block(conn, block, tid, now=now)
    if form.get("open") == "1":
        return RedirectResponse(f"/tasks/{tid}", status_code=303)
    return None


@page
async def bulk_form(request: Request, conn):
    g = Graph.load(conn)
    blocks = store.current_blocks(conn, request.app.state.now())
    parents = sorted((t for t in g.tasks.values() if t.is_open), key=lambda t: t.title.lower())
    return render(request, "bulk.html", parents=parents, blocks=blocks,
                  parent_id=_opt_int(request.query_params.get("parent")))


@action("/tasks/bulk")
async def bulk_create(request, conn, form):
    ids = store.bulk_add(
        conn, form.get("text", ""), now=request.app.state.now(),
        parent_id=_opt_int(form.get("parent_id")), block_id=_opt_int(form.get("block_id")),
    )
    n = len(ids)
    return back({"next": "/tasks"}, "/tasks", flash=f"Added {n} task{'s' if n != 1 else ''}")


@page
async def task_detail(request: Request, conn):
    tid = _path_int(request)
    g = Graph.load(conn)
    t = g.get(tid)
    now = request.app.state.now()
    excluded_parent = {tid, *g.descendants(tid)}
    parent_options = sorted((x for x in g.tasks.values() if x.id not in excluded_parent
                             and (x.is_open or x.id == t.parent_id)), key=lambda x: x.title.lower())
    rel_options = _sorted_for_picking(g, {tid})
    blocks = store.blocks_for_task(conn, tid)
    current = [b for b in store.current_blocks(conn, now) if tid not in b.task_ids]
    return render(
        request, "task.html", g=g, t=t, ancestors=list(reversed(g.ancestors(tid))),
        parent_options=parent_options, rel_options=rel_options,
        blocks=blocks, current=current, history=store.task_history(conn, tid, 30),
        statuses=store.STATUSES,
    )


@action()
async def task_edit(request, conn, form):
    tid = _path_int(request)
    store.update_task(conn, tid, now=request.app.state.now(),
                      title=form.get("title"), notes=form.get("notes"))
    return back(form, f"/tasks/{tid}", flash="Saved")


@action()
async def task_status(request, conn, form):
    tid = _path_int(request)
    store.update_task(conn, tid, now=request.app.state.now(), status=form.get("status", ""))
    return back(form, f"/tasks/{tid}")


@action()
async def task_parent(request, conn, form):
    tid = _path_int(request)
    store.set_parent(conn, tid, _opt_int(form.get("parent_id")), now=request.app.state.now())
    return back(form, f"/tasks/{tid}")


@action()
async def task_subtask(request, conn, form):
    tid = _path_int(request)
    store.create_task(conn, form.get("title", ""), now=request.app.state.now(), parent_id=tid)
    return back(form, f"/tasks/{tid}")


@action()
async def task_relation(request, conn, form):
    """Add or remove a 'blocks' edge. `role` says which side this task is on."""
    tid = _path_int(request)
    other = _opt_int(form.get("other_id"))
    if other is None:
        raise StoreError("pick a task first")
    blocker, blocked = (other, tid) if form.get("role") == "blocked" else (tid, other)
    now = request.app.state.now()
    if form.get("op") == "remove":
        store.remove_blocker(conn, blocker, blocked, now=now)
    else:
        store.add_blocker(conn, blocker, blocked, now=now)
    return back(form, f"/tasks/{tid}")


@action()
async def task_delete(request, conn, form):
    tid = _path_int(request)
    title = Graph.load(conn).get(tid).title
    store.delete_task(conn, tid)
    return back({"next": "/tasks"}, "/tasks", flash=f"Deleted “{title}”")


@page
async def block_list(request: Request, conn):
    now = request.app.state.now()
    blocks = store.list_blocks(conn)
    g = Graph.load(conn)
    groups = {"current": [], "upcoming": [], "past": []}
    for b in blocks:
        groups[b.state(now)].append(b)
    groups["upcoming"].reverse()  # soonest first
    closed = {b.id: store.closed_during(conn, b) for b in groups["past"]}
    local_now = now.astimezone(request.app.state.tz)
    return render(
        request, "blocks.html", g=g, groups=groups, closed=closed, presets=PRESETS,
        default_start=local_now.strftime("%Y-%m-%dT%H:%M"),
        default_end=(local_now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
    )


@action("/now")
async def block_create(request, conn, form):
    now = request.app.state.now()
    preset = form.get("preset")
    if preset:
        starts, ends = preset_window(preset, now, request.app.state.tz)
    else:
        starts = _parse_local(request, form.get("starts_at", ""), "start")
        ends = _parse_local(request, form.get("ends_at", ""), "end")
    bid = store.create_block(conn, starts_at=starts, ends_at=ends, now=now,
                             title=form.get("title", ""))
    if form.get("stay") == "1":
        return None
    return RedirectResponse(f"/time-blocks/{bid}", status_code=303)


@page
async def block_detail(request: Request, conn):
    bid = _path_int(request)
    now = request.app.state.now()
    b = store.get_block(conn, bid)
    g = Graph.load(conn)
    closed = store.closed_during(conn, b)
    others_closed = [g.tasks[t] for t in closed if t not in b.task_ids and t in g.tasks]
    return render(
        request, "block.html", g=g, b=b, state=b.state(now), tasks=[g.get(t) for t in b.task_ids],
        closed=closed, others_closed=others_closed,
        pick=_sorted_for_picking(g, set(b.task_ids)),
    )


@action()
async def block_edit(request, conn, form):
    bid = _path_int(request)
    store.update_block(
        conn, bid, title=form.get("title"),
        starts_at=_parse_local(request, form["starts_at"], "start") if form.get("starts_at") else None,
        ends_at=_parse_local(request, form["ends_at"], "end") if form.get("ends_at") else None,
    )
    return back(form, f"/time-blocks/{bid}", flash="Saved")


@action()
async def block_end(request, conn, form):
    bid = _path_int(request)
    store.end_block(conn, bid, now=request.app.state.now())
    return back(form, f"/time-blocks/{bid}")


@action()
async def block_delete(request, conn, form):
    store.delete_block(conn, _path_int(request))
    return back({"next": "/time-blocks"}, "/time-blocks", flash="Time block deleted")


@action()
async def block_add_task(request, conn, form):
    bid = _path_int(request)
    now = request.app.state.now()
    title = (form.get("title") or "").strip()
    if title:
        tid = store.create_task(conn, title, now=now)
    else:
        tid = _opt_int(form.get("task_id"))
        if tid is None:
            raise StoreError("pick a task or type a new one")
    store.add_to_block(conn, bid, tid, now=now)
    return back(form, f"/time-blocks/{bid}")


@action()
async def block_task_op(request, conn, form):
    bid, tid = _path_int(request), _path_int(request, "task_id")
    op = form.get("op")
    if op == "remove":
        store.remove_from_block(conn, bid, tid)
    elif op in ("up", "down"):
        store.move_in_block(conn, bid, tid, -1 if op == "up" else 1)
    else:
        raise StoreError(f"unknown operation {op!r}")
    return back(form, f"/time-blocks/{bid}")


async def not_found(request: Request, exc):
    return render(request, "error.html", status_code=404, message="Page not found")


exception_handlers = {404: not_found}

routes = [
    Route("/now", home),
    Route("/tasks", task_list, methods=["GET"]),
    Route("/tasks", task_create, methods=["POST"]),
    Route("/tasks/bulk", bulk_form, methods=["GET"]),
    Route("/tasks/bulk", bulk_create, methods=["POST"]),
    Route("/tasks/{id}", task_detail, methods=["GET"]),
    Route("/tasks/{id}", task_edit, methods=["POST"]),
    Route("/tasks/{id}/status", task_status, methods=["POST"]),
    Route("/tasks/{id}/parent", task_parent, methods=["POST"]),
    Route("/tasks/{id}/subtasks", task_subtask, methods=["POST"]),
    Route("/tasks/{id}/relations", task_relation, methods=["POST"]),
    Route("/tasks/{id}/delete", task_delete, methods=["POST"]),
    Route("/time-blocks", block_list, methods=["GET"]),
    Route("/time-blocks", block_create, methods=["POST"]),
    Route("/time-blocks/{id}", block_detail, methods=["GET"]),
    Route("/time-blocks/{id}", block_edit, methods=["POST"]),
    Route("/time-blocks/{id}/end", block_end, methods=["POST"]),
    Route("/time-blocks/{id}/delete", block_delete, methods=["POST"]),
    Route("/time-blocks/{id}/tasks", block_add_task, methods=["POST"]),
    Route("/time-blocks/{id}/tasks/{task_id}", block_task_op, methods=["POST"]),
]
