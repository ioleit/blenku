"""SQLite connection and schema migrations.

The schema is a list of migrations applied in order; PRAGMA user_version records how
many have run. To change the schema, append a migration — never edit an applied one.

All data belongs to a user. A connection carries the user it acts for (`connect(path,
user=...)`); every query in `store` is limited to that user's rows. User 1 is the built-in
local user, used when the app runs without sign-in (on a trusted network, and in tests).
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    CREATE TABLE tasks (
        id          INTEGER PRIMARY KEY,
        title       TEXT NOT NULL,
        notes       TEXT NOT NULL DEFAULT '',
        status      TEXT NOT NULL DEFAULT 'todo'
                    CHECK (status IN ('todo', 'doing', 'done', 'dropped')),
        extra       TEXT NOT NULL DEFAULT '{}',   -- free-form JSON object
        created_at  TEXT NOT NULL,                -- UTC, YYYY-MM-DDTHH:MM:SSZ
        updated_at  TEXT NOT NULL,
        closed_at   TEXT                          -- set while status is done/dropped
    );

    -- kind 'blocks': src must be closed before dst is ready.
    -- kind 'parent': src is the umbrella task of dst.
    CREATE TABLE edges (
        src         INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        dst         INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        kind        TEXT NOT NULL CHECK (kind IN ('blocks', 'parent')),
        created_at  TEXT NOT NULL,
        PRIMARY KEY (src, dst, kind),
        CHECK (src <> dst)
    );
    CREATE UNIQUE INDEX edges_one_parent ON edges(dst) WHERE kind = 'parent';
    CREATE INDEX edges_dst ON edges(dst, kind);

    -- Time blocks are kept forever; they only stop mattering in the UI once ended.
    CREATE TABLE time_blocks (
        id          INTEGER PRIMARY KEY,
        title       TEXT NOT NULL DEFAULT '',
        notes       TEXT NOT NULL DEFAULT '',
        starts_at   TEXT NOT NULL,
        ends_at     TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        CHECK (ends_at > starts_at)
    );

    CREATE TABLE time_block_tasks (
        block_id    INTEGER NOT NULL REFERENCES time_blocks(id) ON DELETE CASCADE,
        task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        position    INTEGER NOT NULL,
        added_at    TEXT NOT NULL,
        PRIMARY KEY (block_id, task_id)
    );
    CREATE INDEX time_block_tasks_task ON time_block_tasks(task_id);

    -- Append-only change log; time-block reports are computed from it.
    CREATE TABLE events (
        id          INTEGER PRIMARY KEY,
        at          TEXT NOT NULL,
        task_id     INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
        kind        TEXT NOT NULL,
        data        TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX events_task ON events(task_id, at);
    CREATE INDEX events_at ON events(at);
    """,
    # 2: quests. A top-level task is a quest: story or side, at most one tracked;
    # updates are its journal, each naming the next move (which sets its icon).
    """
    ALTER TABLE tasks ADD COLUMN arc TEXT NOT NULL DEFAULT 'side'
        CHECK (arc IN ('story', 'side'));
    ALTER TABLE tasks ADD COLUMN tracked_at TEXT;

    CREATE TABLE updates (
        id          INTEGER PRIMARY KEY,
        task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        at          TEXT NOT NULL,
        text        TEXT NOT NULL,
        move        TEXT NOT NULL
    );
    CREATE INDEX updates_task ON updates(task_id, at);
    """,
    # 3: users. Tasks and time blocks belong to one; edges, updates, events and block
    # memberships follow their tasks. Existing data goes to user 1, the local user.
    """
    CREATE TABLE users (
        id           INTEGER PRIMARY KEY,
        external_id  TEXT UNIQUE,              -- '<provider>:<account id>'; NULL for local
        email        TEXT NOT NULL DEFAULT '',
        name         TEXT NOT NULL DEFAULT '',
        created_at   TEXT NOT NULL,
        last_seen_at TEXT
    );
    INSERT INTO users (id, name, created_at)
        VALUES (1, 'Local', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));
    ALTER TABLE tasks ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE time_blocks ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1;
    CREATE INDEX tasks_user ON tasks(user_id);
    CREATE INDEX time_blocks_user ON time_blocks(user_id);
    """,
    # 4: OAuth for the MCP connector. Codes and tokens are stored as SHA-256 hashes.
    """
    CREATE TABLE oauth_clients (
        client_id   TEXT PRIMARY KEY,
        info        TEXT NOT NULL,              -- registered client metadata, JSON
        created_at  TEXT NOT NULL
    );
    CREATE TABLE oauth_requests (               -- authorization requests awaiting consent
        id          TEXT PRIMARY KEY,
        client_id   TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
        params      TEXT NOT NULL,              -- AuthorizationParams, JSON
        expires_at  REAL NOT NULL
    );
    CREATE TABLE oauth_codes (
        code_hash   TEXT PRIMARY KEY,
        client_id   TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        data        TEXT NOT NULL,              -- AuthorizationCode, JSON (code itself left out)
        expires_at  REAL NOT NULL
    );
    CREATE TABLE oauth_tokens (
        token_hash  TEXT PRIMARY KEY,
        kind        TEXT NOT NULL CHECK (kind IN ('access', 'refresh')),
        grant_id    TEXT NOT NULL,              -- one per consent; revoking revokes all its tokens
        client_id   TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        scopes      TEXT NOT NULL,
        resource    TEXT,
        expires_at  INTEGER,
        created_at  TEXT NOT NULL
    );
    CREATE INDEX oauth_tokens_grant ON oauth_tokens(grant_id);
    CREATE INDEX oauth_tokens_user ON oauth_tokens(user_id);
    """,
    # 5: personal API keys, for assistants and scripts on the JSON API. Stored as hashes.
    """
    CREATE TABLE api_keys (
        id           INTEGER PRIMARY KEY,
        user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name         TEXT NOT NULL,
        key_hash     TEXT NOT NULL UNIQUE,
        hint         TEXT NOT NULL,             -- last characters, to tell keys apart
        scope        TEXT NOT NULL CHECK (scope IN ('read', 'write')),
        created_at   TEXT NOT NULL,
        expires_at   TEXT,                      -- NULL: never
        last_used_at TEXT
    );
    CREATE INDEX api_keys_user ON api_keys(user_id);
    """,
]

LOCAL_USER = 1


class Connection(sqlite3.Connection):
    """A connection acting for one user (`user_id`), or for none (`None`: only
    user management and migrations)."""
    user_id: int | None = None


def connect(path: str | Path, user: int | None = None) -> Connection:
    """Open a connection with the pragmas every caller needs, acting for `user`."""
    conn = sqlite3.connect(str(path), timeout=10, factory=Connection)
    conn.user_id = user
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def migrate(path: str | Path) -> int:
    """Create the database if needed and apply pending migrations. Returns the version."""
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {i};\nCOMMIT;")
            version = i
        return version
    finally:
        conn.close()
