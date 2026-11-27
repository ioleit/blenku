"""Domain rules: tasks, edges between tasks, quest fields and updates, time blocks, and
the event log.

Every function takes an open connection (`db.connect`) and commits its own changes, so the
web pages, the JSON API, the MCP server and tests share one set of rules. The connection
names the user it acts for; every function reads and changes only that user's rows, and
a task or time block of another user is reported as not existing.

Derived state (blocked, ready, umbrella progress) is computed in Python from the whole
graph (`Graph.load`). At home scale — thousands of tasks, not millions — that is fast
and keeps new rules easy to add.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

STATUSES = ("todo", "doing", "done", "dropped")
OPEN = frozenset({"todo", "doing"})
EDGE_KINDS = ("blocks", "parent")
TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
TITLE_MAX = 500
UPDATE_MAX = 2000
ARCS = ("story", "side")
# What to do next on a quest; the latest update's move is the quest's icon.
MOVES = {"call": "Call", "wait": "Wait", "buy": "Buy", "go": "Go to", "write": "Write",
         "do": "Do it", "note": "Note"}


class StoreError(ValueError):
    """A request the rules refuse: unknown status, a dependency cycle, ..."""


class NotFound(StoreError):
    pass


def ts(dt: datetime) -> str:
    """Datetime -> stored UTC string. Stored strings sort chronologically."""
    if dt.tzinfo is None:
        raise ValueError("naive datetime; pass an aware one")
    return dt.astimezone(timezone.utc).strftime(TS_FORMAT)


def parse_ts(s: str) -> datetime:
    return datetime.strptime(s, TS_FORMAT).replace(tzinfo=timezone.utc)


def _log(conn: sqlite3.Connection, at: str, task_id: int | None, kind: str, **data) -> None:
    conn.execute(
        "INSERT INTO events (at, task_id, kind, data) VALUES (?, ?, ?, ?)",
        (at, task_id, kind, json.dumps(data, sort_keys=True)),
    )


def _clean_title(title: str | None) -> str:
    title = " ".join((title or "").split())
    if not title:
        raise StoreError("title is empty")
    if len(title) > TITLE_MAX:
        raise StoreError(f"title is longer than {TITLE_MAX} characters")
    return title


def _check_status(status: str) -> None:
    if status not in STATUSES:
        raise StoreError(f"unknown status {status!r}; expected one of {', '.join(STATUSES)}")


def _check_arc(arc: str) -> None:
    if arc not in ARCS:
        raise StoreError(f"unknown arc {arc!r}; expected one of {', '.join(ARCS)}")


def _uid(conn: sqlite3.Connection) -> int:
    uid = getattr(conn, "user_id", None)
    if uid is None:
        raise RuntimeError("this connection acts for no user; use db.connect(path, user=...)")
    return uid


def _require_task(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, _uid(conn))
    ).fetchone()
    if row is None:
        raise NotFound(f"task {task_id} does not exist")
    return row


# --------------------------------------------------------------------------- tasks


@dataclass
class Task:
    id: int
    title: str
    notes: str
    status: str
    extra: dict
    created_at: str
    updated_at: str
    closed_at: str | None
    arc: str = "side"
    tracked_at: str | None = None
    parent_id: int | None = None
    children: list[int] = field(default_factory=list)
    blocked_by: list[int] = field(default_factory=list)   # all direct blockers
    blocks: list[int] = field(default_factory=list)       # tasks this one blocks
    open_blockers: list[int] = field(default_factory=list)
    inherited_blockers: list[int] = field(default_factory=list)  # open blockers of ancestors
    open_children: int = 0

    @property
    def is_open(self) -> bool:
        return self.status in OPEN

    @property
    def is_umbrella(self) -> bool:
        return bool(self.children)

    @property
    def blocked(self) -> bool:
        return bool(self.open_blockers or self.inherited_blockers)

    @property
    def ready(self) -> bool:
        """Open, nothing blocking it or its ancestors, and no open subtasks."""
        return self.is_open and not self.blocked and self.open_children == 0

    @property
    def state(self) -> str:
        """One word for display: todo, doing, blocked, umbrella, done, dropped."""
        if not self.is_open:
            return self.status
        if self.blocked:
            return "blocked"
        if self.open_children:
            return "umbrella"
        return self.status

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "notes": self.notes,
            "status": self.status,
            "state": self.state,
            "ready": self.ready,
            "extra": self.extra,
            "parent_id": self.parent_id,
            "children": self.children,
            "blocked_by": self.blocked_by,
            "blocks": self.blocks,
            "open_blockers": self.open_blockers,
            "inherited_blockers": self.inherited_blockers,
            "open_children": self.open_children,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "closed_at": self.closed_at,
            "arc": self.arc,
            "tracked": self.tracked_at is not None,
        }


def _task_from_row(r: sqlite3.Row) -> Task:
    return Task(
        id=r["id"], title=r["title"], notes=r["notes"], status=r["status"],
        extra=json.loads(r["extra"]), created_at=r["created_at"],
        updated_at=r["updated_at"], closed_at=r["closed_at"], arc=r["arc"],
        tracked_at=r["tracked_at"],
    )


class Graph:
    """All tasks with their edges and derived state."""

    def __init__(self, tasks: dict[int, Task]):
        self.tasks = tasks

    @classmethod
    def load(cls, conn: sqlite3.Connection) -> "Graph":
        uid = _uid(conn)
        tasks = {r["id"]: _task_from_row(r) for r in conn.execute(
            "SELECT * FROM tasks WHERE user_id = ? ORDER BY id", (uid,))}
        edges = _all_edges(conn)
        edges.sort()
        for src, dst, kind in edges:
            if kind == "parent":
                tasks[dst].parent_id = src
                tasks[src].children.append(dst)
            else:
                tasks[dst].blocked_by.append(src)
                tasks[src].blocks.append(dst)
        g = cls(tasks)
        for t in tasks.values():
            t.open_blockers = [b for b in t.blocked_by if tasks[b].is_open]
            t.open_children = sum(1 for c in t.children if tasks[c].is_open)
        for t in tasks.values():
            inherited: list[int] = []
            for a in g.ancestors(t.id):
                inherited.extend(b for b in tasks[a].open_blockers if b not in inherited)
            t.inherited_blockers = inherited
        return g

    def get(self, task_id: int) -> Task:
        try:
            return self.tasks[task_id]
        except KeyError:
            raise NotFound(f"task {task_id} does not exist") from None

    def ancestors(self, task_id: int) -> list[int]:
        """Parent, grandparent, ... (nearest first)."""
        out: list[int] = []
        cur = self.tasks[task_id].parent_id
        while cur is not None and cur not in out:
            out.append(cur)
            cur = self.tasks[cur].parent_id
        return out

    def descendants(self, task_id: int) -> list[int]:
        out: list[int] = []
        stack = list(reversed(self.tasks[task_id].children))
        while stack:
            c = stack.pop()
            if c in out:
                continue
            out.append(c)
            stack.extend(reversed(self.tasks[c].children))
        return out

    def where(self, pred) -> list[Task]:
        return [t for t in self.tasks.values() if pred(t)]

    def tree(self, include) -> list[tuple[Task, int]]:
        """Pre-order (task, depth) list of tasks matching `include`, plus the ancestors
        needed to place them, so the hierarchy stays visible."""
        keep: set[int] = set()
        for t in self.tasks.values():
            if include(t):
                keep.add(t.id)
                keep.update(self.ancestors(t.id))
        out: list[tuple[Task, int]] = []

        def walk(tid: int, depth: int) -> None:
            out.append((self.tasks[tid], depth))
            for c in self.tasks[tid].children:
                if c in keep:
                    walk(c, depth + 1)

        for t in self.tasks.values():
            if t.id in keep and (t.parent_id is None or t.parent_id not in keep):
                walk(t.id, 0)
        return out


def _deadlocks(edges: list[tuple[int, int, str]]) -> bool:
    """True if the edges make some task wait for itself.

    X waits for Y when Y blocks X, Y blocks an ancestor of X, or Y is a subtask of X.
    """
    parent: dict[int, int] = {}
    blockers: dict[int, set[int]] = defaultdict(set)
    children: dict[int, set[int]] = defaultdict(set)
    nodes: set[int] = set()
    for src, dst, kind in edges:
        nodes.update((src, dst))
        if kind == "parent":
            parent[dst] = src
            children[src].add(dst)
        else:
            blockers[dst].add(src)

    waits: dict[int, set[int]] = {}
    for n in nodes:
        deps = set(blockers[n]) | children[n]
        seen = {n}
        cur = parent.get(n)
        while cur is not None and cur not in seen:
            seen.add(cur)
            deps |= blockers[cur]
            cur = parent.get(cur)
        if cur is not None:  # parent chain loops back
            return True
        waits[n] = deps

    color: dict[int, int] = {}  # 1 = on stack, 2 = finished
    for start in waits:
        if color.get(start):
            continue
        color[start] = 1
        stack = [(start, iter(waits[start]))]
        while stack:
            node, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                color[node] = 2
                stack.pop()
            elif color.get(nxt) == 1:
                return True
            elif not color.get(nxt):
                color[nxt] = 1
                stack.append((nxt, iter(waits.get(nxt, ()))))
    return False


def _all_edges(conn: sqlite3.Connection) -> list[tuple[int, int, str]]:
    """The user's edges. Edges only join tasks of one user (both ends are checked)."""
    return [(r[0], r[1], r[2]) for r in conn.execute(
        "SELECT e.src, e.dst, e.kind FROM edges e JOIN tasks t ON t.id = e.dst"
        " WHERE t.user_id = ?", (_uid(conn),))]


def create_task(
    conn: sqlite3.Connection, title: str, *, now: datetime, notes: str = "",
    status: str = "todo", parent_id: int | None = None, extra: dict | None = None,
    arc: str = "side",
) -> int:
    title = _clean_title(title)
    _check_status(status)
    _check_arc(arc)
    if extra is not None and not isinstance(extra, dict):
        raise StoreError("extra must be an object")
    n = ts(now)
    with conn:
        if parent_id is not None:
            _require_task(conn, parent_id)
        cur = conn.execute(
            "INSERT INTO tasks (title, notes, status, extra, created_at, updated_at, closed_at, arc,"
            " user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (title, notes or "", status, json.dumps(extra or {}), n, n,
             None if status in OPEN else n, arc, _uid(conn)),
        )
        tid = cur.lastrowid
        _log(conn, n, tid, "created", title=title, status=status)
        if parent_id is not None:  # a brand-new leaf cannot close a cycle
            conn.execute(
                "INSERT INTO edges (src, dst, kind, created_at) VALUES (?, ?, 'parent', ?)",
                (parent_id, tid, n),
            )
    return tid


def update_task(
    conn: sqlite3.Connection, task_id: int, *, now: datetime, title: str | None = None,
    notes: str | None = None, status: str | None = None, extra: dict | None = None,
    arc: str | None = None,
) -> None:
    """Change fields. `extra` is merged key by key; a None value removes that key."""
    n = ts(now)
    with conn:
        row = _require_task(conn, task_id)
        sets: dict[str, object] = {}
        changed: list[str] = []
        if title is not None:
            title = _clean_title(title)
            if title != row["title"]:
                sets["title"] = title
                changed.append("title")
        if notes is not None and notes != row["notes"]:
            sets["notes"] = notes
            changed.append("notes")
        if extra is not None:
            if not isinstance(extra, dict):
                raise StoreError("extra must be an object")
            merged = json.loads(row["extra"])
            for k, v in extra.items():
                if v is None:
                    merged.pop(k, None)
                else:
                    merged[k] = v
            sets["extra"] = json.dumps(merged)
            changed.append("extra")
        if arc is not None:
            _check_arc(arc)
            if arc != row["arc"]:
                sets["arc"] = arc
                changed.append("arc")
        if status is not None:
            _check_status(status)
            if status != row["status"]:
                sets["status"] = status
                sets["closed_at"] = None if status in OPEN else n
                if status not in OPEN:
                    sets["tracked_at"] = None
                _log(conn, n, task_id, "status", old=row["status"], new=status)
        if not sets:
            return
        sets["updated_at"] = n
        cols = ", ".join(f"{k} = ?" for k in sets)
        conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", (*sets.values(), task_id))
        if changed:
            _log(conn, n, task_id, "edited", fields=changed)


def delete_task(conn: sqlite3.Connection, task_id: int) -> None:
    """Remove a task with its edges, block memberships and history. Subtasks stay,
    without a parent. Prefer status 'dropped' when the history matters."""
    with conn:
        _require_task(conn, task_id)
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))


def set_parent(conn: sqlite3.Connection, child: int, parent: int | None, *, now: datetime) -> None:
    n = ts(now)
    with conn:
        _require_task(conn, child)
        old = conn.execute(
            "SELECT src FROM edges WHERE dst = ? AND kind = 'parent'", (child,)
        ).fetchone()
        old_parent = old[0] if old else None
        if parent == old_parent:
            return
        if parent is not None:
            _require_task(conn, parent)
            if parent == child:
                raise StoreError("a task cannot be its own parent")
            edges = [e for e in _all_edges(conn) if not (e[1] == child and e[2] == "parent")]
            edges.append((parent, child, "parent"))
            if _deadlocks(edges):
                raise StoreError("that parent would create a cycle (a task would wait for itself)")
        conn.execute("DELETE FROM edges WHERE dst = ? AND kind = 'parent'", (child,))
        if parent is not None:
            conn.execute(
                "INSERT INTO edges (src, dst, kind, created_at) VALUES (?, ?, 'parent', ?)",
                (parent, child, n),
            )
        _log(conn, n, child, "parent", old=old_parent, new=parent)


def add_blocker(conn: sqlite3.Connection, blocker: int, blocked: int, *, now: datetime) -> None:
    """`blocker` must be closed before `blocked` is ready."""
    n = ts(now)
    with conn:
        _require_task(conn, blocker)
        _require_task(conn, blocked)
        if blocker == blocked:
            raise StoreError("a task cannot block itself")
        edges = _all_edges(conn)
        if (blocker, blocked, "blocks") in edges:
            return
        if _deadlocks(edges + [(blocker, blocked, "blocks")]):
            raise StoreError("that dependency would create a cycle (a task would wait for itself)")
        conn.execute(
            "INSERT INTO edges (src, dst, kind, created_at) VALUES (?, ?, 'blocks', ?)",
            (blocker, blocked, n),
        )
        _log(conn, n, blocked, "blocker+", task=blocker)


def remove_blocker(conn: sqlite3.Connection, blocker: int, blocked: int, *, now: datetime) -> None:
    with conn:
        _require_task(conn, blocked)
        cur = conn.execute(
            "DELETE FROM edges WHERE src = ? AND dst = ? AND kind = 'blocks'", (blocker, blocked)
        )
        if cur.rowcount:
            _log(conn, ts(now), blocked, "blocker-", task=blocker)


def add_edge(conn: sqlite3.Connection, src: int, dst: int, kind: str, *, now: datetime) -> None:
    if kind == "blocks":
        add_blocker(conn, src, dst, now=now)
    elif kind == "parent":
        set_parent(conn, dst, src, now=now)
    else:
        raise StoreError(f"unknown edge kind {kind!r}; expected one of {', '.join(EDGE_KINDS)}")


def remove_edge(conn: sqlite3.Connection, src: int, dst: int, kind: str, *, now: datetime) -> None:
    if kind == "blocks":
        remove_blocker(conn, src, dst, now=now)
    elif kind == "parent":
        _require_task(conn, dst)
        row = conn.execute(
            "SELECT 1 FROM edges WHERE src = ? AND dst = ? AND kind = 'parent'", (src, dst)
        ).fetchone()
        if row:
            set_parent(conn, dst, None, now=now)
    else:
        raise StoreError(f"unknown edge kind {kind!r}; expected one of {', '.join(EDGE_KINDS)}")


_BULLET = re.compile(r"^(?:(?:[-*+•]|\d+[.)])\s+)?(?:\[[ xX]?\]\s+)?")


def parse_outline(text: str) -> list[tuple[int, str]]:
    """Indented outline -> [(depth, title)]. Bullets and checkboxes are stripped;
    deeper indentation than the line above makes a subtask."""
    out: list[tuple[int, str]] = []
    stack: list[int] = []  # indentation of the current ancestors
    for raw in text.expandtabs(4).splitlines():
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        title = _BULLET.sub("", raw.strip())
        if not title.strip():
            continue
        while stack and stack[-1] >= indent:
            stack.pop()
        out.append((len(stack), title))
        stack.append(indent)
    return out


def bulk_add(
    conn: sqlite3.Connection, text: str, *, now: datetime, parent_id: int | None = None,
    block_id: int | None = None,
) -> list[int]:
    """Create tasks from an indented outline in one transaction. Top-level lines go under
    `parent_id` if given; every created task is added to `block_id` if given."""
    items = parse_outline(text)
    if not items:
        raise StoreError("no tasks in the text")
    for _, title in items:
        _clean_title(title)
    n = ts(now)
    ids: list[int] = []
    with conn:
        if parent_id is not None:
            _require_task(conn, parent_id)
        if block_id is not None:
            _require_block(conn, block_id)
        parents: list[int | None] = [parent_id]
        for depth, title in items:
            del parents[depth + 1:]
            title = _clean_title(title)
            cur = conn.execute(
                "INSERT INTO tasks (title, created_at, updated_at, user_id) VALUES (?, ?, ?, ?)",
                (title, n, n, _uid(conn)),
            )
            tid = cur.lastrowid
            _log(conn, n, tid, "created", title=title, status="todo")
            if parents[depth] is not None:
                conn.execute(
                    "INSERT INTO edges (src, dst, kind, created_at) VALUES (?, ?, 'parent', ?)",
                    (parents[depth], tid, n),
                )
            if block_id is not None:
                _append_to_block(conn, block_id, tid, n)
            parents.append(tid)
            ids.append(tid)
    return ids


def task_history(conn: sqlite3.Connection, task_id: int, limit: int = 50) -> list[dict]:
    _require_task(conn, task_id)
    rows = conn.execute(
        "SELECT at, kind, data FROM events WHERE task_id = ? ORDER BY at DESC, id DESC LIMIT ?",
        (task_id, limit),
    ).fetchall()
    return [{"at": r["at"], "kind": r["kind"], **json.loads(r["data"])} for r in rows]


# -------------------------------------------------------------------------- quests


def track(conn: sqlite3.Connection, task_id: int, *, now: datetime) -> None:
    """Make this the tracked quest; at most one task is tracked at a time."""
    with conn:
        row = _require_task(conn, task_id)
        if row["status"] not in OPEN:
            raise StoreError("only an open quest can be tracked")
        conn.execute("UPDATE tasks SET tracked_at = NULL WHERE tracked_at IS NOT NULL AND user_id = ?",
                     (_uid(conn),))
        conn.execute("UPDATE tasks SET tracked_at = ? WHERE id = ?", (ts(now), task_id))


def untrack(conn: sqlite3.Connection, task_id: int) -> None:
    with conn:
        _require_task(conn, task_id)
        conn.execute("UPDATE tasks SET tracked_at = NULL WHERE id = ?", (task_id,))


@dataclass
class Update:
    id: int
    task_id: int
    at: str
    text: str
    move: str

    @property
    def move_label(self) -> str:
        return MOVES.get(self.move, self.move)

    def to_dict(self) -> dict:
        return {"id": self.id, "task_id": self.task_id, "at": self.at, "text": self.text,
                "move": self.move}


def add_update(
    conn: sqlite3.Connection, task_id: int, text: str, *, now: datetime, move: str = "note",
) -> int:
    """Add a journal entry to a task. `move` names what to do next (see MOVES)."""
    text = (text or "").strip()
    if not text:
        raise StoreError("the update is empty")
    if len(text) > UPDATE_MAX:
        raise StoreError(f"the update is longer than {UPDATE_MAX} characters")
    if move not in MOVES:
        raise StoreError(f"unknown move {move!r}; expected one of {', '.join(MOVES)}")
    n = ts(now)
    with conn:
        _require_task(conn, task_id)
        cur = conn.execute(
            "INSERT INTO updates (task_id, at, text, move) VALUES (?, ?, ?, ?)",
            (task_id, n, text, move),
        )
        conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (n, task_id))
        _log(conn, n, task_id, "update", move=move)
    return cur.lastrowid


def delete_update(conn: sqlite3.Connection, task_id: int, update_id: int) -> None:
    with conn:
        _require_task(conn, task_id)
        cur = conn.execute("DELETE FROM updates WHERE id = ? AND task_id = ?", (update_id, task_id))
        if not cur.rowcount:
            raise NotFound(f"update {update_id} of task {task_id} does not exist")


def _update_from_row(r: sqlite3.Row) -> Update:
    return Update(id=r["id"], task_id=r["task_id"], at=r["at"], text=r["text"], move=r["move"])


def list_updates(conn: sqlite3.Connection, task_id: int) -> list[Update]:
    """A task's updates, newest first."""
    _require_task(conn, task_id)
    rows = conn.execute(
        "SELECT * FROM updates WHERE task_id = ? ORDER BY at DESC, id DESC", (task_id,)
    ).fetchall()
    return [_update_from_row(r) for r in rows]


def latest_updates(conn: sqlite3.Connection) -> dict[int, Update]:
    """The newest update of every task that has one."""
    rows = conn.execute(
        "SELECT u.* FROM updates u JOIN tasks t ON t.id = u.task_id WHERE t.user_id = ?"
        " AND u.id = (SELECT id FROM updates WHERE task_id = u.task_id"
        " ORDER BY at DESC, id DESC LIMIT 1)", (_uid(conn),)
    ).fetchall()
    return {r["task_id"]: _update_from_row(r) for r in rows}


# --------------------------------------------------------------------- time blocks


@dataclass
class TimeBlock:
    id: int
    title: str
    notes: str
    starts_at: str
    ends_at: str
    created_at: str
    task_ids: list[int] = field(default_factory=list)

    def state(self, now: datetime) -> str:
        n = ts(now)
        if n < self.starts_at:
            return "upcoming"
        if n < self.ends_at:
            return "current"
        return "past"

    def to_dict(self, now: datetime) -> dict:
        return {
            "id": self.id, "title": self.title, "notes": self.notes,
            "starts_at": self.starts_at, "ends_at": self.ends_at,
            "created_at": self.created_at, "state": self.state(now),
            "task_ids": self.task_ids,
        }


def _require_block(conn: sqlite3.Connection, block_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM time_blocks WHERE id = ? AND user_id = ?", (block_id, _uid(conn))
    ).fetchone()
    if row is None:
        raise NotFound(f"time block {block_id} does not exist")
    return row


def _block_from_row(conn: sqlite3.Connection, r: sqlite3.Row) -> TimeBlock:
    ids = [x[0] for x in conn.execute(
        "SELECT task_id FROM time_block_tasks WHERE block_id = ? ORDER BY position", (r["id"],)
    )]
    return TimeBlock(
        id=r["id"], title=r["title"], notes=r["notes"], starts_at=r["starts_at"],
        ends_at=r["ends_at"], created_at=r["created_at"], task_ids=ids,
    )


def create_block(
    conn: sqlite3.Connection, *, starts_at: datetime, ends_at: datetime, now: datetime,
    title: str = "", notes: str = "",
) -> int:
    s, e = ts(starts_at), ts(ends_at)
    if e <= s:
        raise StoreError("a time block must end after it starts")
    with conn:
        cur = conn.execute(
            "INSERT INTO time_blocks (title, notes, starts_at, ends_at, created_at, user_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (" ".join((title or "").split()), notes or "", s, e, ts(now), _uid(conn)),
        )
    return cur.lastrowid


def get_block(conn: sqlite3.Connection, block_id: int) -> TimeBlock:
    return _block_from_row(conn, _require_block(conn, block_id))


def list_blocks(conn: sqlite3.Connection) -> list[TimeBlock]:
    """All time blocks, latest start first."""
    rows = conn.execute("SELECT * FROM time_blocks WHERE user_id = ? ORDER BY starts_at DESC, id DESC",
                        (_uid(conn),)).fetchall()
    return [_block_from_row(conn, r) for r in rows]


def current_blocks(conn: sqlite3.Connection, now: datetime) -> list[TimeBlock]:
    """Blocks running now, latest start first."""
    n = ts(now)
    rows = conn.execute(
        "SELECT * FROM time_blocks WHERE starts_at <= ? AND ends_at > ? AND user_id = ?"
        " ORDER BY starts_at DESC, id DESC", (n, n, _uid(conn)),
    ).fetchall()
    return [_block_from_row(conn, r) for r in rows]


def update_block(
    conn: sqlite3.Connection, block_id: int, *, title: str | None = None,
    notes: str | None = None, starts_at: datetime | None = None, ends_at: datetime | None = None,
) -> None:
    with conn:
        row = _require_block(conn, block_id)
        s = ts(starts_at) if starts_at else row["starts_at"]
        e = ts(ends_at) if ends_at else row["ends_at"]
        if e <= s:
            raise StoreError("a time block must end after it starts")
        conn.execute(
            "UPDATE time_blocks SET title = ?, notes = ?, starts_at = ?, ends_at = ? WHERE id = ?",
            (" ".join(title.split()) if title is not None else row["title"],
             notes if notes is not None else row["notes"], s, e, block_id),
        )


def end_block(conn: sqlite3.Connection, block_id: int, *, now: datetime) -> None:
    """End a running block now."""
    with conn:
        row = _require_block(conn, block_id)
        n = ts(now)
        if not (row["starts_at"] <= n < row["ends_at"]):
            raise StoreError("only a running time block can be ended")
        if n == row["starts_at"]:  # ended in its first second: keep ends_at > starts_at
            n = ts(parse_ts(n) + timedelta(seconds=1))
        conn.execute("UPDATE time_blocks SET ends_at = ? WHERE id = ?", (n, block_id))


def delete_block(conn: sqlite3.Connection, block_id: int) -> None:
    with conn:
        _require_block(conn, block_id)
        conn.execute("DELETE FROM time_blocks WHERE id = ?", (block_id,))


def _append_to_block(conn: sqlite3.Connection, block_id: int, task_id: int, at: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO time_block_tasks (block_id, task_id, position, added_at)"
        " VALUES (?, ?, (SELECT COALESCE(MAX(position), 0) + 1 FROM time_block_tasks"
        " WHERE block_id = ?), ?)",
        (block_id, task_id, block_id, at),
    )


def add_to_block(conn: sqlite3.Connection, block_id: int, task_id: int, *, now: datetime) -> None:
    with conn:
        _require_block(conn, block_id)
        _require_task(conn, task_id)
        _append_to_block(conn, block_id, task_id, ts(now))


def remove_from_block(conn: sqlite3.Connection, block_id: int, task_id: int) -> None:
    with conn:
        _require_block(conn, block_id)
        conn.execute(
            "DELETE FROM time_block_tasks WHERE block_id = ? AND task_id = ?", (block_id, task_id)
        )


def move_in_block(conn: sqlite3.Connection, block_id: int, task_id: int, delta: int) -> None:
    """Move a task up (delta < 0) or down (delta > 0) in the block's order."""
    with conn:
        _require_block(conn, block_id)
        ids = [r[0] for r in conn.execute(
            "SELECT task_id FROM time_block_tasks WHERE block_id = ? ORDER BY position", (block_id,)
        )]
        if task_id not in ids:
            raise NotFound(f"task {task_id} is not in time block {block_id}")
        i = ids.index(task_id)
        j = max(0, min(len(ids) - 1, i + delta))
        ids.insert(j, ids.pop(i))
        for pos, tid in enumerate(ids, start=1):
            conn.execute(
                "UPDATE time_block_tasks SET position = ? WHERE block_id = ? AND task_id = ?",
                (pos, block_id, tid),
            )


def blocks_for_task(conn: sqlite3.Connection, task_id: int) -> list[TimeBlock]:
    rows = conn.execute(
        "SELECT b.* FROM time_blocks b JOIN time_block_tasks bt ON bt.block_id = b.id"
        " WHERE bt.task_id = ? AND b.user_id = ? ORDER BY b.starts_at DESC", (task_id, _uid(conn)),
    ).fetchall()
    return [_block_from_row(conn, r) for r in rows]


def closed_during(conn: sqlite3.Connection, block: TimeBlock) -> dict[int, str]:
    """Tasks whose status changed to done/dropped within the block's window, mapped to
    the last such status. Survives later reopening, since it reads the event log."""
    rows = conn.execute(
        # end inclusive: "mark done, then End now" often lands in the same second
        "SELECT task_id, data FROM events WHERE kind = 'status' AND at >= ? AND at <= ?"
        " AND task_id IN (SELECT id FROM tasks WHERE user_id = ?)"
        " ORDER BY at, id", (block.starts_at, block.ends_at, _uid(conn)),
    ).fetchall()
    out: dict[int, str] = {}
    for r in rows:
        new = json.loads(r["data"])["new"]
        if new in ("done", "dropped"):
            out[r["task_id"]] = new
        else:
            out.pop(r["task_id"], None)
    return out


# --------------------------------------------------------------------------- users
# These act across users, so they take a connection made without a user.


@dataclass
class User:
    id: int
    external_id: str | None
    email: str
    name: str
    created_at: str


def _user_from_row(r: sqlite3.Row) -> User:
    return User(id=r["id"], external_id=r["external_id"], email=r["email"], name=r["name"],
                created_at=r["created_at"])


def sign_in(conn: sqlite3.Connection, *, external_id: str, email: str, name: str,
            now: datetime) -> User:
    """The user for an account at the sign-in provider ('<provider>:<id>'), created on
    first sign-in."""
    if not external_id:
        raise StoreError("no account id")
    n = ts(now)
    with conn:
        conn.execute(
            "INSERT INTO users (external_id, email, name, created_at, last_seen_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT (external_id) DO UPDATE SET"
            " email = excluded.email, name = excluded.name, last_seen_at = excluded.last_seen_at",
            (external_id, email or "", name or "", n, n),
        )
    return _user_from_row(conn.execute(
        "SELECT * FROM users WHERE external_id = ?", (external_id,)).fetchone())


def get_user(conn: sqlite3.Connection, user_id: int) -> User:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise NotFound(f"user {user_id} does not exist")
    return _user_from_row(row)


def delete_user(conn: sqlite3.Connection, user_id: int) -> None:
    """Delete a user and everything they own, for good."""
    with conn:
        get_user(conn, user_id)
        conn.execute("DELETE FROM tasks WHERE user_id = ?", (user_id,))  # cascades
        conn.execute("DELETE FROM time_blocks WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
