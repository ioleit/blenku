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

from . import db, quests
from .oauth import SCOPE, Provider
from .openapi import DESCRIPTION
from .store import StoreError

INSTRUCTIONS = DESCRIPTION

MoveName = Literal["call", "wait", "buy", "go", "write", "do", "note"]
Kind = Literal["story", "side"]
ObjectiveState = Literal["open", "done", "dropped"]

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
CREATE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)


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
        """Run fn(conn, now) for the caller; refusals come back as tool errors with the reason."""
        conn = connect()
        try:
            return fn(conn, now())
        except StoreError as e:
            raise ToolError(str(e)) from None
        finally:
            conn.close()

    def changed(fn, quest_id: int):
        """Do fn(conn, now), then return the quest as it is now."""
        def go(conn, n):
            fn(conn, n)
            return quests.quest_json(conn, n, quest_id)
        return run(go)

    # ------------------------------------------------------------------- read

    @server.tool(title="List quests", annotations=READ)
    def list_quests(section: Literal["open", "story", "side", "completed", "all"] = "open") -> dict:
        """The quest log as the user sees it: open story and side quests with each one's next
        move and progress, plus the tracked quest and the player's level. "completed" lists
        finished quests, newest first."""
        return run(lambda conn, n: quests.log_json(conn, n, section))

    @server.tool(title="Get quest", annotations=READ)
    def get_quest(quest_id: int) -> dict:
        """One quest in full: notes, objectives, what it requires and unlocks, and its journal
        of updates and milestones (newest first, up to 30)."""
        return run(lambda conn, n: quests.quest_json(conn, n, quest_id))

    # ----------------------------------------------------------------- create

    @server.tool(title="Start quest", annotations=CREATE)
    def start_quest(title: str, kind: Kind = "side", notes: str = "",
                    objectives: list[str] | None = None, requires: list[int] | None = None,
                    track: bool = False) -> dict:
        """Start a quest: "story" for a big goal in the user's life, "side" for everything
        else. Optionally with objectives (steps, in order), quests it requires first, and as
        the tracked quest."""
        def go(conn, n):
            qid = quests.start_quest(conn, n, title, kind=kind, notes=notes, objectives=objectives,
                                     requires=requires, track=track)
            return quests.quest_json(conn, n, qid)
        return run(go)

    @server.tool(title="Log quest update", annotations=CREATE)
    def log_update(quest_id: int, text: str, next_move: MoveName = "note") -> dict:
        """Add to a quest's journal: what happened and what's next. `next_move` becomes the
        quest's icon: call, wait, buy, go (go somewhere), write, do (do it yourself), note."""
        return changed(lambda conn, n: quests.log_update(conn, n, quest_id, text, next_move), quest_id)

    @server.tool(title="Add objective", annotations=CREATE)
    def add_objective(quest_id: int, title: str) -> dict:
        """Add an objective (a step) at the end of a quest's objectives."""
        return changed(lambda conn, n: quests.add_objective(conn, n, quest_id, title), quest_id)

    @server.tool(title="Add requirement", annotations=CREATE)
    def add_requirement(quest_id: int, required_quest_id: int) -> dict:
        """Make a quest require another quest first: it stays locked until that one is
        complete. Refused if it would make a cycle."""
        return changed(lambda conn, n: quests.add_requirement(conn, n, quest_id, required_quest_id), quest_id)

    # ----------------------------------------------------------------- change

    @server.tool(title="Advance quest", annotations=CHANGE)
    def advance_quest(quest_id: int) -> dict:
        """Mark the quest's next open objective done; with none left, complete the quest.
        Returns what was finished ("objective" or "quest") and the quest."""
        def go(conn, n):
            finished = quests.advance(conn, n, quest_id)
            return {"finished": finished, "quest": quests.quest_json(conn, n, quest_id)}
        return run(go)

    @server.tool(title="Complete quest", annotations=CHANGE)
    def complete_quest(quest_id: int) -> dict:
        """Complete a quest. Refused while it is locked or has open objectives."""
        return changed(lambda conn, n: quests.complete_quest(conn, n, quest_id), quest_id)

    @server.tool(title="Drop quest", annotations=CHANGE)
    def drop_quest(quest_id: int) -> dict:
        """Give up a quest, keeping it and its journal in the history."""
        return changed(lambda conn, n: quests.drop_quest(conn, n, quest_id), quest_id)

    @server.tool(title="Reopen quest", annotations=CHANGE)
    def reopen_quest(quest_id: int) -> dict:
        """Reopen a completed or dropped quest."""
        return changed(lambda conn, n: quests.reopen_quest(conn, n, quest_id), quest_id)

    @server.tool(title="Edit quest", annotations=CHANGE)
    def edit_quest(quest_id: int, title: str | None = None, notes: str | None = None,
                   kind: Kind | None = None) -> dict:
        """Rename a quest, replace its notes, or move it between story and side."""
        return changed(lambda conn, n: quests.edit_quest(conn, n, quest_id, title=title, notes=notes,
                                                         kind=kind), quest_id)

    @server.tool(title="Set objective", annotations=CHANGE)
    def set_objective(quest_id: int, objective_id: int, state: ObjectiveState | None = None,
                      title: str | None = None) -> dict:
        """Mark an objective done, open (reopen) or dropped, and/or rename it."""
        def go(conn, n):
            if title is not None:
                quests.edit_objective(conn, n, quest_id, objective_id, title)
            if state is not None:
                quests.set_objective(conn, n, quest_id, objective_id, state)
        return changed(go, quest_id)

    @server.tool(title="Delete objective", annotations=CHANGE)
    def delete_objective(quest_id: int, objective_id: int) -> dict:
        """Delete an objective for good."""
        return changed(lambda conn, n: quests.delete_objective(conn, quest_id, objective_id), quest_id)

    @server.tool(title="Remove requirement", annotations=CHANGE)
    def remove_requirement(quest_id: int, required_quest_id: int) -> dict:
        """Remove a requirement from a quest."""
        return changed(lambda conn, n: quests.remove_requirement(conn, n, quest_id, required_quest_id), quest_id)

    @server.tool(title="Track quest", annotations=CHANGE)
    def track_quest(quest_id: int | None = None) -> dict:
        """Make a quest the tracked one (only one is), or stop tracking with null."""
        def go(conn, n):
            quests.track_quest(conn, n, quest_id)
            return {"tracked": quest_id}
        return run(go)

    @server.tool(title="Delete update", annotations=CHANGE)
    def delete_update(quest_id: int, update_id: int) -> dict:
        """Delete one journal update (ids are in get_quest's journal)."""
        return changed(lambda conn, n: quests.delete_update(conn, quest_id, update_id), quest_id)

    @server.tool(title="Delete quest", annotations=CHANGE)
    def delete_quest(quest_id: int) -> dict:
        """Delete a quest with its objectives and journal, for good. To keep the history,
        drop it instead."""
        def go(conn, n):
            return {"deleted": {"id": quest_id, "title": quests.delete_quest(conn, quest_id)}}
        return run(go)

    return server
