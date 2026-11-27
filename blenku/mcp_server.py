"""MCP server: the signed-in user's quest log as tools, at /mcp (Streamable HTTP).

Read tools never change anything; every change is its own tool, so a client can ask before
each one. With sign-in on, requests need an OAuth access token from `oauth.Provider` and act
for its user; in local mode they act for the local user without a token.
"""
from __future__ import annotations

from typing import Callable, Literal

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import db, quests, store
from .oauth import SCOPE, Provider
from .store import Graph, StoreError

INSTRUCTIONS = """Blenku is the user's personal task tracker, shown as a video-game quest log.
A quest is a top-level task: kind "story" for big life goals, "side" for everything else.
A quest's subtasks are its objectives. A quest can require other quests (it is locked until
they are done) and unlocks the quests that require it. Updates form a quest's journal; each
update names the next move (call, wait, buy, go, write, do, note), which becomes the quest's
icon. One quest at a time can be tracked. Times are UTC."""

MoveName = Literal["call", "wait", "buy", "go", "write", "do", "note"]
Kind = Literal["story", "side"]
Status = Literal["todo", "doing", "done", "dropped"]

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
CREATE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)


def _summary(q: quests.Quest, tracked_id: int | None) -> dict:
    t = q.task
    return {
        "id": t.id, "title": t.title, "kind": t.arc, "status": t.status,
        "locked": q.icon == "lock", "tracked": t.id == tracked_id, "newly_unlocked": q.new,
        "next_move": ({"move": q.last_update.move, "text": q.last_update.text,
                       "at": q.last_update.at} if q.last_update else None),
        "line": q.line,
        "objectives_done": q.objectives_done, "objectives_total": len(q.objectives),
    }


def _ref(t: store.Task) -> dict:
    return {"id": t.id, "title": t.title, "status": t.status}


def create_server(db_path, *, now: Callable, base_url: str | None,
                  provider: Provider | None) -> MCPServer:
    auth = None
    if provider is not None:
        auth = AuthSettings(
            issuer_url=base_url, resource_server_url=base_url + "/mcp",
            service_documentation_url=base_url + "/docs",
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[SCOPE], validate_token_resource=False,  # Provider checks it
        )
    server = MCPServer(
        name="blenku", title="Blenku", instructions=INSTRUCTIONS,
        website_url=base_url, auth_server_provider=provider, auth=auth,
    )

    def connect():
        if provider is None:
            return db.connect(db_path, user=db.LOCAL_USER)
        token = get_access_token()
        if token is None or not token.subject:
            raise ToolError("not signed in")
        return db.connect(db_path, user=int(token.subject))

    def run(fn):
        """Run fn(conn) for the caller; refusals come back as tool errors with the reason."""
        conn = connect()
        try:
            return fn(conn)
        except StoreError as e:
            raise ToolError(str(e)) from None
        finally:
            conn.close()

    def quest_detail(conn, quest_id: int) -> dict:
        g = Graph.load(conn)
        t = g.get(quest_id)
        q = quests.quest(g, t, store.latest_updates(conn).get(t.id), now())
        tracked = next((x.id for x in g.tasks.values() if x.tracked_at), None)
        return {
            **_summary(q, tracked), "notes": t.notes, "parent_id": t.parent_id,
            "created_at": t.created_at, "closed_at": t.closed_at,
            "objectives": [_ref(o) for o in q.objectives],
            "requires": [_ref(g.tasks[b]) for b in t.blocked_by],
            "unlocks": [_ref(g.tasks[d]) for d in t.blocks],
            "journal": [{"at": e.at, "label": e.label, "text": e.text, "update_id": e.update_id}
                        for e in quests.journal(conn, g, t)[:30]],
        }

    # ------------------------------------------------------------------- read

    @server.tool(title="List quests", annotations=READ)
    def list_quests(section: Literal["open", "story", "side", "completed", "all"] = "open") -> dict:
        """List the user's quests with each one's next move and progress. "open" gives story
        and side quests still in play; "completed" gives finished ones (newest first)."""
        def go(conn):
            n = now()
            log = quests.quest_log(conn, n, store.ts(n))
            tracked = log.tracked.task.id if log.tracked else None
            parts = {"story": log.story, "side": log.side, "completed": log.completed}
            names = {"open": ["story", "side"], "all": ["story", "side", "completed"]}.get(section, [section])
            return {name: [_summary(q, tracked) for q in parts[name]] for name in names}
        return run(go)

    @server.tool(title="Get quest", annotations=READ)
    def get_quest(quest_id: int) -> dict:
        """One quest (or any task) in full: notes, objectives, what it requires and unlocks,
        and its journal of updates and milestones (newest first, up to 30)."""
        return run(lambda conn: quest_detail(conn, quest_id))

    @server.tool(title="Search tasks", annotations=READ)
    def search_tasks(text: str = "", status: list[Status] | None = None,
                     ready_only: bool = False) -> dict:
        """Find tasks of any level (quests and objectives) whose title or notes contain
        `text`, optionally limited to statuses or to tasks that are ready to work on."""
        def go(conn):
            needle = text.lower()
            found = [t for t in Graph.load(conn).tasks.values()
                     if (not needle or needle in t.title.lower() or needle in t.notes.lower())
                     and (not status or t.status in status) and (not ready_only or t.ready)]
            return {"tasks": [{**_ref(t), "kind": t.arc, "parent_id": t.parent_id, "state": t.state}
                              for t in found[:100]], "total": len(found)}
        return run(go)

    # ----------------------------------------------------------------- create

    @server.tool(title="Create quest", annotations=CREATE)
    def create_quest(title: str, kind: Kind = "side", notes: str = "",
                     objectives: list[str] | None = None, requires_quest_ids: list[int] | None = None,
                     track: bool = False) -> dict:
        """Start a new quest, optionally with objectives (in order), quests it requires
        first, and as the tracked quest."""
        def go(conn):
            n = now()
            tid = store.create_task(conn, title, now=n, arc=kind, notes=notes)
            for o in objectives or []:
                store.create_task(conn, o, now=n, parent_id=tid)
            for r in requires_quest_ids or []:
                store.add_blocker(conn, r, tid, now=n)
            if track:
                store.track(conn, tid, now=n)
            return quest_detail(conn, tid)
        return run(go)

    @server.tool(title="Log quest update", annotations=CREATE)
    def log_update(quest_id: int, text: str, next_move: MoveName = "note") -> dict:
        """Add a journal entry to a quest: what happened and what's next. `next_move` becomes
        the quest's icon: call, wait, buy, go (go somewhere), write, do (do it yourself), note."""
        def go(conn):
            store.add_update(conn, quest_id, text, now=now(), move=next_move)
            return quest_detail(conn, quest_id)
        return run(go)

    @server.tool(title="Add objective", annotations=CREATE)
    def add_objective(quest_id: int, title: str) -> dict:
        """Add an objective (a step) at the end of a quest's objectives."""
        def go(conn):
            store.create_task(conn, title, now=now(), parent_id=quest_id)
            return quest_detail(conn, quest_id)
        return run(go)

    @server.tool(title="Add requirement", annotations=CREATE)
    def add_requirement(quest_id: int, required_id: int) -> dict:
        """Make a quest require another task first: it stays locked until that one is done.
        Refused if it would make a cycle."""
        def go(conn):
            store.add_blocker(conn, required_id, quest_id, now=now())
            return quest_detail(conn, quest_id)
        return run(go)

    # ----------------------------------------------------------------- change

    @server.tool(title="Set task status", annotations=CHANGE)
    def set_status(task_id: int, status: Status) -> dict:
        """Set the status of a quest or objective: todo, doing, done (completes it) or
        dropped. Use todo to reopen."""
        def go(conn):
            g = Graph.load(conn)
            if status == "done" and g.get(task_id).blocked:
                raise ToolError("that task is still locked by an unfinished requirement")
            store.update_task(conn, task_id, now=now(), status=status)
            return quest_detail(conn, task_id)
        return run(go)

    @server.tool(title="Edit quest", annotations=CHANGE)
    def edit_quest(quest_id: int, title: str | None = None, notes: str | None = None,
                   kind: Kind | None = None) -> dict:
        """Change a quest's or objective's title, notes (replaced) or kind."""
        def go(conn):
            store.update_task(conn, quest_id, now=now(), title=title, notes=notes, arc=kind)
            return quest_detail(conn, quest_id)
        return run(go)

    @server.tool(title="Remove requirement", annotations=CHANGE)
    def remove_requirement(quest_id: int, required_id: int) -> dict:
        """Remove a requirement from a quest."""
        def go(conn):
            store.remove_blocker(conn, required_id, quest_id, now=now())
            return quest_detail(conn, quest_id)
        return run(go)

    @server.tool(title="Move task", annotations=CHANGE)
    def move_task(task_id: int, parent_id: int | None = None) -> dict:
        """Make a task an objective of `parent_id`, or a quest of its own when `parent_id`
        is null."""
        def go(conn):
            store.set_parent(conn, task_id, parent_id, now=now())
            return quest_detail(conn, task_id)
        return run(go)

    @server.tool(title="Track quest", annotations=CHANGE)
    def track_quest(quest_id: int | None = None) -> dict:
        """Make a quest the tracked one (only one is), or stop tracking with null."""
        def go(conn):
            if quest_id is None:
                for t in Graph.load(conn).where(lambda t: t.tracked_at):
                    store.untrack(conn, t.id)
                return {"tracked": None}
            store.track(conn, quest_id, now=now())
            return {"tracked": quest_id}
        return run(go)

    @server.tool(title="Delete update", annotations=CHANGE)
    def delete_update(quest_id: int, update_id: int) -> dict:
        """Delete one journal update (ids are in get_quest's journal)."""
        def go(conn):
            store.delete_update(conn, quest_id, update_id)
            return quest_detail(conn, quest_id)
        return run(go)

    @server.tool(title="Delete task", annotations=CHANGE)
    def delete_task(task_id: int) -> dict:
        """Delete a quest or objective for good, with its journal. Its objectives stay, as
        quests of their own. To keep history, set status dropped instead."""
        def go(conn):
            title = Graph.load(conn).get(task_id).title
            store.delete_task(conn, task_id)
            return {"deleted": {"id": task_id, "title": title}}
        return run(go)

    return server
