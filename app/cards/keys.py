"""Access keys of the cards API.

Deliberately not lane keys: a lane key sits in a project's files and may belong
to another person. A card key has one role and sees every project's cards. Only
its sha256 is stored, so the value can be shown exactly once.
"""
from __future__ import annotations

import hashlib
import secrets as pysecrets
import time

from . import store

ROLES = ("author", "worker")
_TOUCH_EVERY = 60  # seconds between last_used_at writes


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _view(row) -> dict:
    return {"id": row["id"], "label": row["label"], "role": row["role"], "createdAt": row["created_at"],
            "lastUsedAt": row["last_used_at"], "revokedAt": row["revoked_at"]}


def create(label: str, role: str) -> tuple[dict, str]:
    """A new key as (description, value). The value is not recoverable later."""
    label = store.clean_line("label", label, limit=64)
    if role not in ROLES:
        raise ValueError(f"role must be one of {', '.join(ROLES)}")
    raw = pysecrets.token_urlsafe(32)
    with store.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO card_keys(label, role, key_hash, created_at) VALUES(?, ?, ?, ?)",
            (label, role, _hash(raw), int(time.time())),
        )
        row = conn.execute("SELECT * FROM card_keys WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _view(row), raw


def list_keys() -> list[dict]:
    with store.reading() as conn:
        return [_view(r) for r in conn.execute("SELECT * FROM card_keys ORDER BY id")]


def revoke(key_id: int) -> dict:
    with store.transaction() as conn:
        conn.execute("UPDATE card_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                     (int(time.time()), key_id))
        row = conn.execute("SELECT * FROM card_keys WHERE id = ?", (key_id,)).fetchone()
        if not row:
            raise store.NotFound(str(key_id))
        return _view(row)


def find(raw: str) -> dict | None:
    """The live key with this value. Looked up by hash: the values are random
    256-bit strings, so timing of the lookup tells nothing about them."""
    if not raw:
        return None
    with store.reading() as conn:
        row = conn.execute("SELECT * FROM card_keys WHERE key_hash = ? AND revoked_at IS NULL",
                           (_hash(raw),)).fetchone()
    if not row:
        return None
    now = int(time.time())
    if (row["last_used_at"] or 0) < now - _TOUCH_EVERY:
        with store.transaction() as conn:
            conn.execute("UPDATE card_keys SET last_used_at = ? WHERE id = ?", (now, row["id"]))
    return _view(row)
