"""Personal API keys: long-lived bearer keys a user makes on /account for an assistant or a
script, on the JSON API only (the MCP connector uses OAuth). A key is shown once; only its
SHA-256 hash is stored. Scope `read` allows GET requests only. Keys expire after the
chosen number of days, or never."""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import db, store

PREFIX = "blk_"
SCOPES = ("read", "write")
NAME_MAX = 80
EXPIRY_DAYS = {"30": 30, "90": 90, "365": 365, "never": None}


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass
class ApiKey:
    id: int
    name: str
    hint: str
    scope: str
    created_at: str
    expires_at: str | None
    last_used_at: str | None

    def expired(self, now: datetime) -> bool:
        return self.expires_at is not None and self.expires_at <= store.ts(now)


def create(db_path, user_id: int, name: str, scope: str, now: datetime,
           expires: str = "90") -> tuple[ApiKey, str]:
    """Make a key; returns it with the secret, which is never available again."""
    name = " ".join((name or "").split())
    if not name:
        raise store.StoreError("give the key a name, e.g. the assistant that will use it")
    if len(name) > NAME_MAX:
        raise store.StoreError(f"the name is longer than {NAME_MAX} characters")
    if scope not in SCOPES:
        raise store.StoreError(f"unknown scope {scope!r}; expected read or write")
    if expires not in EXPIRY_DAYS:
        raise store.StoreError(f"unknown expiry {expires!r}; expected 30, 90, 365 or never")
    days = EXPIRY_DAYS[expires]
    expires_at = store.ts(now + timedelta(days=days)) if days else None
    key = PREFIX + secrets.token_urlsafe(32)
    conn = db.connect(db_path)
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO api_keys (user_id, name, key_hash, hint, scope, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, name, _hash(key), key[-4:], scope, store.ts(now), expires_at))
        row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return _from_row(row), key


def _from_row(r) -> ApiKey:
    return ApiKey(id=r["id"], name=r["name"], hint=r["hint"], scope=r["scope"],
                  created_at=r["created_at"], expires_at=r["expires_at"],
                  last_used_at=r["last_used_at"])


def list_for(db_path, user_id: int) -> list[ApiKey]:
    conn = db.connect(db_path)
    try:
        rows = conn.execute("SELECT * FROM api_keys WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()
    finally:
        conn.close()
    return [_from_row(r) for r in rows]


def revoke(db_path, user_id: int, key_id: int) -> None:
    conn = db.connect(db_path)
    try:
        with conn:
            if not conn.execute("DELETE FROM api_keys WHERE id = ? AND user_id = ?",
                                (key_id, user_id)).rowcount:
                raise store.NotFound(f"key {key_id} does not exist")
    finally:
        conn.close()


def check(db_path, key: str, now: datetime) -> tuple[int, str] | None:
    """(user id, scope) for a valid, unexpired key, else None. Records when it was last
    used (at most once a minute)."""
    if not key.startswith(PREFIX):
        return None
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT id, user_id, scope, expires_at, last_used_at FROM api_keys"
                           " WHERE key_hash = ?", (_hash(key),)).fetchone()
        n = store.ts(now)
        if row is None or (row["expires_at"] is not None and row["expires_at"] <= n):
            return None
        if row["last_used_at"] is None or row["last_used_at"] < store.ts(now - timedelta(minutes=1)):
            with conn:
                conn.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (n, row["id"]))
        return row["user_id"], row["scope"]
    finally:
        conn.close()
