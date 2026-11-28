"""Quests: the model the user, the JSON API and the MCP tools all share.

A quest is a top-level task (no parent); its subtasks are its objectives, its blockers are
what it requires, and the tasks it blocks are what it unlocks. This module has the views
(the log, a quest's journal, the completion screen), the actions people take on quests, and
the JSON shape of a quest. The underlying rules (cycles, users) live in `store`.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import store
from .store import Graph, Task, Update, parse_ts, ts

NEW_FOR = timedelta(hours=24)   # a quest counts as newly unlocked this long
QUESTS_PER_LEVEL = 3


@dataclass
class Quest:
    task: Task
    icon: str            # a move from store.MOVES, or "lock" / "quest"
    line: str            # one line under the title: latest update, objective or requirement
    last_update: Update | None
    objectives: list[Task]
    new: bool            # unlocked within NEW_FOR
    activity: str        # latest of updated_at and the newest update

    @property
    def current_objective(self) -> Task | None:
        return next((o for o in self.objectives if o.is_open), None)

    @property
    def objectives_done(self) -> int:
        return sum(1 for o in self.objectives if o.status == "done")


def _objectives(g: Graph, t: Task) -> list[Task]:
    return [g.tasks[c] for c in t.children]


def _requirements(g: Graph, t: Task) -> list[Task]:
    """Open tasks holding this one up: its own blockers, then its ancestors'."""
    return [g.tasks[b] for b in [*t.open_blockers, *t.inherited_blockers]]


def _newly_unlocked(g: Graph, t: Task, now: datetime) -> bool:
    if not t.is_open or t.blocked or not t.blocked_by:
        return False
    closed = [g.tasks[b].closed_at for b in t.blocked_by if g.tasks[b].closed_at]
    return bool(closed) and parse_ts(max(closed)) >= now - NEW_FOR


def quest(g: Graph, t: Task, last: Update | None, now: datetime) -> Quest:
    objectives = _objectives(g, t)
    current = next((o for o in objectives if o.is_open), None)
    reqs = _requirements(g, t)
    if t.is_open and reqs:
        icon, line = "lock", f"Locked · needs “{reqs[0].title}”"
    elif last is not None:
        icon, line = last.move, last.text
    elif current is not None:
        done = sum(1 for o in objectives if not o.is_open)
        icon, line = "quest", f"Objective {done + 1} of {len(objectives)} · {current.title}"
    elif t.notes.strip():
        icon, line = "quest", t.notes.strip().split("\n")[0]
    elif t.blocks:
        icon, line = "quest", f"Unlocks “{g.tasks[t.blocks[0]].title}”"
    else:
        icon, line = "quest", ""
    if not t.is_open:
        icon = "done"
    activity = max(t.updated_at, last.at) if last else t.updated_at
    return Quest(task=t, icon=icon, line=line, last_update=last, objectives=objectives,
                 new=_newly_unlocked(g, t, now), activity=activity)


@dataclass
class Log:
    story: list[Quest]
    side: list[Quest]
    completed: list[Quest]
    tracked: Quest | None
    player: "Player"


def _sort_key(q: Quest):
    # playable before locked, then most recent activity first
    return (q.icon == "lock", _neg(q.activity))


def _neg(s: str) -> str:
    """Sort key that orders timestamp strings newest first."""
    return "".join(chr(0x10FFFF - ord(c)) for c in s)


def quest_log(conn: sqlite3.Connection, now: datetime, recent_closed: str) -> Log:
    """All quests by section. Quests closed since `recent_closed` stay in their section,
    so a mis-tap can be undone; older ones are under completed."""
    g = Graph.load(conn)
    latest = store.latest_updates(conn)
    quests = [quest(g, t, latest.get(t.id), now) for t in g.tasks.values() if t.parent_id is None]
    in_play = [q for q in quests if q.task.is_open
               or (q.task.closed_at and q.task.closed_at >= recent_closed)]
    completed = sorted((q for q in quests if q not in in_play and q.task.status == "done"),
                       key=lambda q: q.task.closed_at or "", reverse=True)
    tracked = next((q for q in quests if q.task.tracked_at and q.task.is_open), None)
    return Log(
        story=sorted((q for q in in_play if q.task.arc == "story"), key=_sort_key),
        side=sorted((q for q in in_play if q.task.arc == "side"), key=_sort_key),
        completed=completed, tracked=tracked, player=player(g, now),
    )


@dataclass
class Player:
    done: int            # quests completed, ever
    this_week: int       # quests completed in the last 7 days
    level: int
    progress: float      # 0..1 towards the next level


def player(g: Graph, now: datetime) -> Player:
    closed = [t for t in g.tasks.values() if t.parent_id is None and t.status == "done"]
    week = ts(now - timedelta(days=7))
    done = len(closed)
    return Player(
        done=done, this_week=sum(1 for t in closed if t.closed_at and t.closed_at >= week),
        level=1 + done // QUESTS_PER_LEVEL,
        progress=(done % QUESTS_PER_LEVEL) / QUESTS_PER_LEVEL,
    )


@dataclass
class Entry:
    """One line of a quest's journal."""
    at: str
    icon: str
    label: str
    text: str
    update_id: int | None = None   # set for updates, which can be deleted


def journal(conn: sqlite3.Connection, g: Graph, t: Task) -> list[Entry]:
    """Updates plus the milestones from the event log: started, objectives done,
    requirements met, completed. Newest first."""
    out = [Entry(at=u.at, icon=u.move, label=u.move_label, text=u.text, update_id=u.id)
           for u in store.list_updates(conn, t.id)]
    titles = {o.id: o.title for o in _objectives(g, t)}
    blockers = {b: g.tasks[b].title for b in t.blocked_by}
    ids = [t.id, *titles, *blockers]
    rows = conn.execute(
        f"SELECT at, task_id, kind, data FROM events WHERE task_id IN ({','.join('?' * len(ids))})"
        " AND kind IN ('created', 'status') ORDER BY at, id", ids,
    ).fetchall()
    for r in rows:
        data, tid = json.loads(r["data"]), r["task_id"]
        if tid == t.id:
            if r["kind"] == "created":
                out.append(Entry(r["at"], "star", "Quest started", ""))
            elif data["new"] == "done":
                out.append(Entry(r["at"], "done", "Quest complete", ""))
            elif data["new"] == "dropped":
                out.append(Entry(r["at"], "note", "Quest dropped", ""))
            elif data["old"] in ("done", "dropped"):
                out.append(Entry(r["at"], "star", "Quest reopened", ""))
        elif r["kind"] == "status" and data["new"] == "done":
            if tid in titles:
                out.append(Entry(r["at"], "done", "Objective done", titles[tid]))
            else:
                out.append(Entry(r["at"], "unlock", "Requirement met", blockers[tid]))
    out.sort(key=lambda e: e.at, reverse=True)
    return out


@dataclass
class Completion:
    quest: Quest
    took: str
    updates: int
    unlocked: list[Task] = field(default_factory=list)


def completion(conn: sqlite3.Connection, task_id: int, now: datetime) -> Completion:
    g = Graph.load(conn)
    t = g.get(task_id)
    q = quest(g, t, None, now)
    days = (parse_ts(t.closed_at or ts(now)) - parse_ts(t.created_at)).days
    took = "under a day" if days < 1 else f"{days} day{'s' if days != 1 else ''}"
    updates = len(store.list_updates(conn, task_id))
    unlocked = [g.tasks[d] for d in t.blocks if g.tasks[d].is_open and not g.tasks[d].blocked]
    return Completion(quest=q, took=took, updates=updates, unlocked=unlocked)


# --------------------------------------------------------------------------- actions
# What a person (or an agent acting for them) can do with quests. Pages, the JSON API and
# the MCP tools all call these, so they share one vocabulary and one set of rules. Each
# takes a connection acting for the user.

KINDS = store.ARCS


def _require_quest(g: Graph, quest_id: int) -> Task:
    t = g.get(quest_id)
    if t.parent_id is not None:
        top = g.ancestors(t.id)[-1]
        raise store.StoreError(
            f"{quest_id} is an objective of quest {top} (“{g.tasks[top].title}”), not a quest")
    return t


def _require_objective(g: Graph, quest_id: int, objective_id: int) -> Task:
    q = _require_quest(g, quest_id)
    if objective_id not in q.children:
        raise store.NotFound(f"quest {quest_id} has no objective {objective_id}")
    return g.tasks[objective_id]


def start_quest(conn, now: datetime, title: str, *, kind: str = "side", notes: str = "",
                objectives: list[str] | None = None, requires: list[int] | None = None,
                track: bool = False) -> int:
    """Start a quest, optionally with objectives (in order), required quests and tracking."""
    g = Graph.load(conn)
    for r in requires or []:
        _require_quest(g, r)
    qid = store.create_task(conn, title, now=now, arc=kind, notes=notes or "")
    for o in objectives or []:
        if o.strip():
            store.create_task(conn, o, now=now, parent_id=qid)
    for r in requires or []:
        store.add_blocker(conn, r, qid, now=now)
    if track:
        store.track(conn, qid, now=now)
    return qid


def edit_quest(conn, now: datetime, quest_id: int, *, title: str | None = None,
               notes: str | None = None, kind: str | None = None) -> None:
    _require_quest(Graph.load(conn), quest_id)
    store.update_task(conn, quest_id, now=now, title=title, notes=notes, arc=kind)


def log_update(conn, now: datetime, quest_id: int, text: str, next_move: str = "note") -> int:
    _require_quest(Graph.load(conn), quest_id)
    return store.add_update(conn, quest_id, text, now=now, move=next_move)


def delete_update(conn, quest_id: int, update_id: int) -> None:
    _require_quest(Graph.load(conn), quest_id)
    store.delete_update(conn, quest_id, update_id)


def add_objective(conn, now: datetime, quest_id: int, title: str) -> int:
    q = _require_quest(Graph.load(conn), quest_id)
    if not q.is_open:
        raise store.StoreError("the quest is closed; reopen it first")
    return store.create_task(conn, title, now=now, parent_id=quest_id)


def edit_objective(conn, now: datetime, quest_id: int, objective_id: int, title: str) -> None:
    _require_objective(Graph.load(conn), quest_id, objective_id)
    store.update_task(conn, objective_id, now=now, title=title)


def set_objective(conn, now: datetime, quest_id: int, objective_id: int, state: str) -> None:
    """state: done, open (reopen) or dropped."""
    _require_objective(Graph.load(conn), quest_id, objective_id)
    status = {"done": "done", "open": "todo", "dropped": "dropped"}.get(state)
    if status is None:
        raise store.StoreError(f"unknown objective state {state!r}; expected done, open or dropped")
    store.update_task(conn, objective_id, now=now, status=status)


def delete_objective(conn, quest_id: int, objective_id: int) -> None:
    g = Graph.load(conn)
    _require_objective(g, quest_id, objective_id)
    for d in reversed(g.descendants(objective_id)):
        store.delete_task(conn, d)
    store.delete_task(conn, objective_id)


def complete_quest(conn, now: datetime, quest_id: int) -> None:
    g = Graph.load(conn)
    q = _require_quest(g, quest_id)
    if q.blocked:
        names = ", ".join(f"“{g.tasks[b].title}”" for b in q.open_blockers)
        raise store.StoreError(f"this quest is still locked: it needs {names} first")
    open_objectives = [g.tasks[c] for c in q.children if g.tasks[c].is_open]
    if open_objectives:
        names = ", ".join(f"“{o.title}”" for o in open_objectives)
        raise store.StoreError(f"objectives still open: {names}. Mark them done or dropped first")
    store.update_task(conn, quest_id, now=now, status="done")


def advance(conn, now: datetime, quest_id: int) -> str:
    """Finish the next open objective, or with none left the quest. Returns what was
    finished: 'objective' or 'quest'."""
    g = Graph.load(conn)
    q = _require_quest(g, quest_id)
    current = next((g.tasks[c] for c in q.children if g.tasks[c].is_open), None)
    if current is not None:
        store.update_task(conn, current.id, now=now, status="done")
        return "objective"
    complete_quest(conn, now, quest_id)
    return "quest"


def drop_quest(conn, now: datetime, quest_id: int) -> None:
    _require_quest(Graph.load(conn), quest_id)
    store.update_task(conn, quest_id, now=now, status="dropped")


def reopen_quest(conn, now: datetime, quest_id: int) -> None:
    _require_quest(Graph.load(conn), quest_id)
    store.update_task(conn, quest_id, now=now, status="todo")


def add_requirement(conn, now: datetime, quest_id: int, required_quest_id: int) -> None:
    g = Graph.load(conn)
    _require_quest(g, quest_id)
    _require_quest(g, required_quest_id)
    store.add_blocker(conn, required_quest_id, quest_id, now=now)


def remove_requirement(conn, now: datetime, quest_id: int, required_quest_id: int) -> None:
    _require_quest(Graph.load(conn), quest_id)
    store.remove_blocker(conn, required_quest_id, quest_id, now=now)


def track_quest(conn, now: datetime, quest_id: int | None) -> None:
    """Track a quest (only one is), or stop tracking with None."""
    g = Graph.load(conn)
    if quest_id is None:
        for t in g.where(lambda t: t.tracked_at):
            store.untrack(conn, t.id)
        return
    _require_quest(g, quest_id)
    store.track(conn, quest_id, now=now)


def delete_quest(conn, quest_id: int) -> str:
    """Delete a quest with its objectives and journal, for good. Returns its title."""
    g = Graph.load(conn)
    q = _require_quest(g, quest_id)
    for d in reversed(g.descendants(quest_id)):
        store.delete_task(conn, d)
    store.delete_task(conn, quest_id)
    return q.title


# ------------------------------------------------------------------------------ JSON
# One shape for the JSON API and the MCP tools.

def _status(t: Task) -> str:
    return {"done": "complete", "dropped": "dropped"}.get(t.status, "open")


def _objective_json(o: Task) -> dict:
    return {"id": o.id, "title": o.title,
            "state": {"done": "done", "dropped": "dropped"}.get(o.status, "open")}


def summary_json(q: Quest, tracked_id: int | None) -> dict:
    t = q.task
    return {
        "id": t.id, "title": t.title, "kind": t.arc, "status": _status(t),
        "locked": q.icon == "lock", "tracked": t.id == tracked_id, "newly_unlocked": q.new,
        "next_move": ({"move": q.last_update.move, "text": q.last_update.text,
                       "at": q.last_update.at} if q.last_update and t.is_open else None),
        "line": q.line,
        "objectives_done": q.objectives_done, "objectives_total": len(q.objectives),
    }


def log_json(conn, now: datetime, section: str = "open") -> dict:
    """The quest log as the user sees it. section: open (story + side), story, side,
    completed, all."""
    log = quest_log(conn, now, ts(now))
    tracked = log.tracked.task.id if log.tracked else None
    parts = {"story": log.story, "side": log.side, "completed": log.completed}
    names = {"open": ["story", "side"], "all": ["story", "side", "completed"]}.get(section)
    if names is None:
        if section not in parts:
            raise store.StoreError(f"unknown section {section!r}; expected open, story, side, completed or all")
        names = [section]
    p = log.player
    return {
        **{name: [summary_json(q, tracked) for q in parts[name]] for name in names},
        "tracked": tracked,
        "player": {"level": p.level, "quests_completed": p.done, "this_week": p.this_week},
    }


def quest_json(conn, now: datetime, quest_id: int) -> dict:
    g = Graph.load(conn)
    t = _require_quest(g, quest_id)
    q = quest(g, t, store.latest_updates(conn).get(t.id), now)
    tracked = next((x.id for x in g.tasks.values() if x.tracked_at), None)
    return {
        **summary_json(q, tracked), "notes": t.notes,
        "created_at": t.created_at, "closed_at": t.closed_at,
        "objectives": [_objective_json(o) for o in q.objectives],
        "requires": [{"id": g.tasks[b].id, "title": g.tasks[b].title, "status": _status(g.tasks[b])}
                     for b in t.blocked_by],
        "unlocks": [{"id": g.tasks[d].id, "title": g.tasks[d].title, "status": _status(g.tasks[d])}
                    for d in t.blocks],
        "journal": [{"at": e.at, "kind": "update" if e.update_id else "milestone",
                     "label": e.label, "text": e.text,
                     **({"update_id": e.update_id, "next_move": e.icon} if e.update_id else {})}
                    for e in journal(conn, g, t)[:30]],
    }
