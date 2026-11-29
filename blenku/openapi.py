"""OpenAPI 3.1 description of the JSON API, for assistants that import tools from a spec."""
from __future__ import annotations

from .store import MOVES

DESCRIPTION = """Blenku is a personal task tracker shown as a video-game quest log. Everything
the user tracks is a quest: kind "story" for the big goals in their life, "side" for
everything else ("let's make a side quest for this"). A quest has objectives (its steps, in
order), can require other quests (it is locked until they are complete) and unlocks the
quests that require it. Updates form a quest's journal: what happened, plus the next move
(call, wait, buy, go, write, do, note), which becomes the quest's icon in the log. One quest
at a time can be tracked. Times are UTC."""

MOVE_ENUM = list(MOVES)


def _ref(name: str) -> dict:
    return {"$ref": f"#/components/schemas/{name}"}


def _json(schema: dict, description: str = "OK") -> dict:
    return {"description": description, "content": {"application/json": {"schema": schema}}}


ERRORS = {
    "400": _json(_ref("Error"), "Refused, with the reason (e.g. a quest is still locked)"),
    "401": _json(_ref("Error"), "Missing or invalid credentials"),
    "403": _json(_ref("Error"), "The API key is read-only"),
    "404": _json(_ref("Error"), "No such quest, objective or update"),
}


def _op(op_id: str, summary: str, *, body: dict | None = None, ok: dict | None = None,
        status: str = "200", params: list[str] = (), query: list[dict] = ()) -> dict:
    op = {
        "operationId": op_id, "summary": summary,
        "parameters": [{"name": p, "in": "path", "required": True, "schema": {"type": "integer"}}
                       for p in params] + list(query),
        "responses": {status: ok or _json(_ref("Quest")), **ERRORS},
    }
    if body is not None:
        op["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
    return op


def _obj(props: dict, required: list[str] = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required),
            "additionalProperties": False}


TITLE = {"type": "string", "minLength": 1, "maxLength": 500}
KIND = {"type": "string", "enum": ["story", "side"]}
MOVE = {"type": "string", "enum": MOVE_ENUM,
        "description": "call, wait, buy, go (go somewhere), write, do (do it yourself), note"}


def spec(base_url: str) -> dict:
    q = ["id"]
    return {
        "openapi": "3.1.0",
        "info": {"title": "Blenku", "version": "1.0", "description": DESCRIPTION},
        "servers": [{"url": base_url + "/api"}],
        "security": [{"bearer": []}],
        "components": {
            "securitySchemes": {"bearer": {
                "type": "http", "scheme": "bearer",
                "description": "A personal API key from Blenku's Account page (blk_…), or a connector access token"}},
            "schemas": {
                "Error": _obj({"error": {"type": "string"}}, ["error"]),
                "NextMove": _obj({"move": MOVE, "text": {"type": "string"},
                                  "at": {"type": "string", "format": "date-time"}}),
                "QuestSummary": _obj({
                    "id": {"type": "integer"}, "title": {"type": "string"}, "kind": KIND,
                    "status": {"type": "string", "enum": ["open", "complete", "dropped"]},
                    "locked": {"type": "boolean", "description": "waiting for a required quest"},
                    "tracked": {"type": "boolean"}, "newly_unlocked": {"type": "boolean"},
                    "next_move": {"oneOf": [_ref("NextMove"), {"type": "null"}],
                                  "description": "the latest update, while the quest is open"},
                    "line": {"type": "string", "description": "the line the log shows under the title"},
                    "objectives_done": {"type": "integer"}, "objectives_total": {"type": "integer"},
                }),
                "Quest": {"allOf": [_ref("QuestSummary"), _obj({
                    "notes": {"type": "string"},
                    "created_at": {"type": "string"}, "closed_at": {"type": ["string", "null"]},
                    "objectives": {"type": "array", "items": _obj({
                        "id": {"type": "integer"}, "title": {"type": "string"},
                        "state": {"type": "string", "enum": ["open", "done", "dropped"]}})},
                    "requires": {"type": "array", "items": _obj({
                        "id": {"type": "integer"}, "title": {"type": "string"}, "status": {"type": "string"}})},
                    "unlocks": {"type": "array", "items": _obj({
                        "id": {"type": "integer"}, "title": {"type": "string"}, "status": {"type": "string"}})},
                    "journal": {"type": "array", "description": "newest first, up to 30", "items": _obj({
                        "at": {"type": "string"}, "kind": {"type": "string", "enum": ["update", "milestone"]},
                        "label": {"type": "string"}, "text": {"type": "string"},
                        "update_id": {"type": "integer"}, "next_move": MOVE})},
                })]},
                "Log": _obj({
                    "story": {"type": "array", "items": _ref("QuestSummary")},
                    "side": {"type": "array", "items": _ref("QuestSummary")},
                    "completed": {"type": "array", "items": _ref("QuestSummary")},
                    "tracked": {"type": ["integer", "null"]},
                    "player": _obj({"level": {"type": "integer"}, "quests_completed": {"type": "integer"},
                                    "this_week": {"type": "integer"}}),
                }),
            },
        },
        "paths": {
            "/quests": {
                "get": _op("listQuests", "The quest log: open story and side quests with their next moves",
                           ok=_json(_ref("Log")), query=[{
                               "name": "section", "in": "query", "required": False,
                               "schema": {"type": "string", "enum": ["open", "story", "side", "completed", "all"],
                                          "default": "open"}}]),
                "post": _op("startQuest", "Start a quest", status="201", ok=_json(_ref("Quest"), "Created"),
                            body=_obj({"title": TITLE, "kind": {**KIND, "default": "side"},
                                       "notes": {"type": "string"},
                                       "objectives": {"type": "array", "items": {"type": "string"},
                                                      "description": "steps, in order"},
                                       "requires": {"type": "array", "items": {"type": "integer"},
                                                    "description": "ids of quests that must be complete first"},
                                       "track": {"type": "boolean"}}, ["title"])),
            },
            "/quests/{id}": {
                "get": _op("getQuest", "A quest in full: objectives, requirements, journal", params=q),
                "patch": _op("editQuest", "Rename, change notes or kind, track or untrack", params=q,
                             body=_obj({"title": TITLE, "notes": {"type": "string"}, "kind": KIND,
                                        "tracked": {"type": "boolean"}})),
                "delete": _op("deleteQuest", "Delete a quest with its objectives and journal, for good",
                              params=q, ok=_json(_obj({"deleted": _obj({"id": {"type": "integer"},
                                                                         "title": {"type": "string"}})}))),
            },
            "/quests/{id}/advance": {"post": _op(
                "advanceQuest", "Mark the next open objective done; with none left, complete the quest",
                params=q, ok=_json(_obj({"finished": {"type": "string", "enum": ["objective", "quest"]},
                                         "quest": _ref("Quest")})))},
            "/quests/{id}/complete": {"post": _op(
                "completeQuest", "Complete a quest (refused while it is locked or has open objectives)", params=q)},
            "/quests/{id}/drop": {"post": _op("dropQuest", "Give up a quest, keeping its history", params=q)},
            "/quests/{id}/reopen": {"post": _op("reopenQuest", "Reopen a completed or dropped quest", params=q)},
            "/quests/{id}/updates": {"post": _op(
                "logUpdate", "Add to a quest's journal: what happened and the next move", params=q,
                status="201", ok=_json(_ref("Quest"), "Logged"),
                body=_obj({"text": {"type": "string", "minLength": 1},
                           "next_move": {**MOVE, "default": "note"}}, ["text"]))},
            "/quests/{id}/updates/{update_id}": {"delete": _op(
                "deleteUpdate", "Delete one journal update", params=["id", "update_id"])},
            "/quests/{id}/objectives": {"post": _op(
                "addObjective", "Add an objective at the end", params=q, status="201",
                ok=_json(_ref("Quest"), "Added"), body=_obj({"title": TITLE}, ["title"]))},
            "/quests/{id}/objectives/{objective_id}": {
                "patch": _op("editObjective", "Rename an objective or set it done, open or dropped",
                             params=["id", "objective_id"],
                             body=_obj({"title": TITLE,
                                        "state": {"type": "string", "enum": ["open", "done", "dropped"]}})),
                "delete": _op("deleteObjective", "Delete an objective", params=["id", "objective_id"]),
            },
            "/quests/{id}/requirements/{required_id}": {
                "put": _op("addRequirement", "The quest requires another quest first (refused if it makes a cycle)",
                           params=["id", "required_id"]),
                "delete": _op("removeRequirement", "Remove a requirement", params=["id", "required_id"]),
            },
        },
    }
