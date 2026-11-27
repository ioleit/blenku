"""The quest view of the task graph: the quest log, a quest's journal, the completion screen.

A quest is a top-level task (no parent); its subtasks are its objectives, its blockers are
what it requires, and the tasks it blocks are what it unlocks. Nothing here changes data;
the rules live in `store`.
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
