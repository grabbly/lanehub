"""SQLite storage and state machine for dev cards (docs/CARDS-SPEC.md).

Every change of a card is ONE conditional UPDATE (status, and where it matters
owner and version, are part of its WHERE) in the same transaction as the event
that describes it. A change that no longer applies raises Conflict with the
card as it is now. Questions, answers, reports and reviews live in the
append-only event log, so a second report never overwrites the first one.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from typing import Any, Iterator

from .. import db

STATUSES = ("draft", "todo", "doing", "blocked", "review", "done", "cancelled")
OPEN_STATUSES = ("draft", "todo", "doing", "blocked", "review")
PRIORITIES = ("high", "normal", "low")
LINE_MAX = 300
TEXT_MAX = 64_000

ID_RE = re.compile(r"[0-9]{8}-[0-9]{4}-[a-z0-9-]{1,80}")
PROJECT_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
SIGNATURE_RE = re.compile(r"[0-9a-f]{64}")

TEXT_FIELDS = ("task", "context", "allowed", "forbidden", "checks")
LINE_FIELDS = ("title", "repo", "base", "branch")

CARDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS card_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL,
    role TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    last_used_at INTEGER,
    revoked_at INTEGER
);
CREATE TABLE IF NOT EXISTS dev_cards (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    title TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal',
    repo TEXT NOT NULL,
    base TEXT NOT NULL,
    branch TEXT NOT NULL,
    task TEXT NOT NULL DEFAULT '',
    context TEXT NOT NULL DEFAULT '',
    allowed TEXT NOT NULL DEFAULT '',
    forbidden TEXT NOT NULL DEFAULT '',
    checks TEXT NOT NULL DEFAULT '',
    signature TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    claimed_by TEXT NOT NULL DEFAULT '',
    claimed_at INTEGER,
    progress INTEGER NOT NULL DEFAULT 0,
    eta_min INTEGER,
    now_text TEXT NOT NULL DEFAULT '',
    progress_at INTEGER,
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    done_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_dev_cards_status ON dev_cards(status, project);
CREATE TABLE IF NOT EXISTS dev_card_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id TEXT NOT NULL,
    project TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dev_card_events_card ON dev_card_events(card_id, id);
"""


class Conflict(Exception):
    """The card is not in the state this change needs; carries it as it is now."""

    def __init__(self, card: dict):
        super().__init__(f"card is '{card['status']}', version {card['version']}")
        self.card = card


class NotFound(LookupError):
    pass


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """A write transaction that holds the write lock from its first statement."""
    conn = db.connect()
    try:
        conn.executescript(CARDS_SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def reading() -> Iterator[sqlite3.Connection]:
    conn = db.connect()
    try:
        conn.executescript(CARDS_SCHEMA)
        yield conn
    finally:
        conn.close()


# --- validation -----------------------------------------------------------


def clean_line(name: str, value: Any, *, required: bool = True, limit: int = LINE_MAX) -> str:
    """A single line. Line breaks are refused, not stripped: the value ends up
    in the header of a local card file, where a second line is another field."""
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"{name} is required")
    if len(text) > limit:
        raise ValueError(f"{name} is longer than {limit} characters")
    if any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in text):
        raise ValueError(f"{name} must be one line without control characters")
    return text


def clean_text(name: str, value: Any, *, required: bool = False) -> str:
    text = str(value or "").replace("\r\n", "\n").strip()
    if required and not text:
        raise ValueError(f"{name} is required")
    if len(text) > TEXT_MAX:
        raise ValueError(f"{name} is longer than {TEXT_MAX} characters")
    if any(unicodedata.category(ch) == "Cc" and ch not in "\n\t" for ch in text):
        raise ValueError(f"{name} contains control characters")
    return text


def clean_branch(name: str, value: Any) -> str:
    text = clean_line(name, value)
    if not BRANCH_RE.fullmatch(text) or ".." in text or "//" in text or text.endswith(("/", ".", ".lock")):
        raise ValueError(f"{name} is not a valid branch name")
    return text


def clean_signature(value: Any) -> str:
    text = str(value or "").strip()
    if not SIGNATURE_RE.fullmatch(text):
        raise ValueError("signature must be 64 hex digits")
    return text


def clean_int(name: str, value: Any, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name} must be a whole number {low}..{high}")
    return value


def _clean_fields(fields: dict) -> dict:
    """Validate the editable fields that are present in `fields`."""
    out: dict[str, str] = {}
    for name, value in fields.items():
        if name in TEXT_FIELDS:
            out[name] = clean_text(name, value)
        elif name in ("base", "branch"):
            out[name] = clean_branch(name, value)
        elif name in LINE_FIELDS:
            out[name] = clean_line(name, value)
        elif name == "priority":
            if value not in PRIORITIES:
                raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}")
            out[name] = value
        else:
            raise ValueError(f"{name} can't be edited")
    return out


# --- rows -----------------------------------------------------------------


def _card(row: sqlite3.Row, full: bool = True) -> dict:
    out = {
        "id": row["id"], "project": row["project"], "title": row["title"], "priority": row["priority"],
        "repo": row["repo"], "base": row["base"], "branch": row["branch"],
        "status": row["status"], "claimedBy": row["claimed_by"], "claimedAt": row["claimed_at"],
        "progress": row["progress"], "etaMin": row["eta_min"], "now": row["now_text"],
        "progressAt": row["progress_at"], "version": row["version"], "createdBy": row["created_by"],
        "createdAt": row["created_at"], "updatedAt": row["updated_at"], "doneAt": row["done_at"],
    }
    if full:
        out.update({name: row[name] for name in TEXT_FIELDS})
        out["signature"] = row["signature"]
    return out


def _event(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "cardId": row["card_id"], "project": row["project"], "actor": row["actor"],
        "action": row["action"], "text": row["text"], "payload": json.loads(row["payload_json"]), "at": row["at"],
    }


def _row(conn: sqlite3.Connection, card_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM dev_cards WHERE id = ?", (card_id,)).fetchone()
    if not row:
        raise NotFound(card_id)
    return row


def _add_event(conn: sqlite3.Connection, row: sqlite3.Row, actor: str, action: str,
               text: str, payload: dict, now: int) -> None:
    conn.execute(
        "INSERT INTO dev_card_events(card_id, project, actor, action, text, payload_json, at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (row["id"], row["project"], actor, action, text,
         json.dumps(payload, ensure_ascii=False, sort_keys=True), now),
    )


# --- reading --------------------------------------------------------------


def get_card(card_id: str) -> dict:
    """The whole card with its event log."""
    with reading() as conn:
        card = _card(_row(conn, card_id))
        card["events"] = [_event(r) for r in conn.execute(
            "SELECT * FROM dev_card_events WHERE card_id = ? ORDER BY id", (card_id,))]
    return card


def list_cards(statuses: tuple[str, ...] = OPEN_STATUSES, project: str | None = None) -> list[dict]:
    """Cards without their long texts: high priority first, then oldest first."""
    for status in statuses:
        if status not in STATUSES:
            raise ValueError(f"unknown status '{status}'")
    if not statuses:
        return []
    sql = f"SELECT * FROM dev_cards WHERE status IN ({', '.join('?' for _ in statuses)})"
    args: list[Any] = list(statuses)
    if project:
        sql += " AND project = ?"
        args.append(project)
    sql += " ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, created_at, id"
    with reading() as conn:
        return [_card(r, full=False) for r in conn.execute(sql, args)]


def list_events(since: int = 0, limit: int = 100, project: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM dev_card_events WHERE id > ?", [since]
    if project:
        sql += " AND project = ?"
        args.append(project)  # type: ignore[arg-type]
    with reading() as conn:
        return [_event(r) for r in conn.execute(sql + " ORDER BY id LIMIT ?", [*args, limit])]


# --- writing --------------------------------------------------------------


def create_card(card_id: str, project: str, actor: str, **fields: Any) -> dict:
    card_id = str(card_id or "").strip()
    if not ID_RE.fullmatch(card_id):
        raise ValueError("id must look like YYYYMMDD-HHMM-project-slug")
    project = str(project or "").strip()
    if not PROJECT_RE.fullmatch(project):
        raise ValueError("project may hold letters, digits, dot, dash and underscore (up to 64)")
    for name in LINE_FIELDS:
        fields.setdefault(name, "")  # required: refused below when empty
    clean = _clean_fields(fields)
    now = int(time.time())
    values = {"id": card_id, "project": project, **clean, "status": "draft", "created_by": actor,
              "created_at": now, "updated_at": now}
    with transaction() as conn:
        existing = conn.execute("SELECT * FROM dev_cards WHERE id = ?", (card_id,)).fetchone()
        if existing:
            raise Conflict(_card(existing))
        conn.execute(
            f"INSERT INTO dev_cards({', '.join(values)}) VALUES({', '.join('?' for _ in values)})",
            list(values.values()),
        )
        row = _row(conn, card_id)
        _add_event(conn, row, actor, "created", "", {"title": row["title"]}, now)
        return _card(row)


def edit_card(card_id: str, actor: str, version: int, **fields: Any) -> dict:
    """Change a draft. Anything later is frozen: it has been signed."""
    clean = _clean_fields(fields)
    if not clean:
        raise ValueError("nothing to change")
    sets = ", ".join(f"{name} = ?" for name in clean)
    now = int(time.time())
    with transaction() as conn:
        cur = conn.execute(
            f"UPDATE dev_cards SET {sets}, version = version + 1, updated_at = ? "
            "WHERE id = ? AND status = 'draft' AND version = ?",
            (*clean.values(), now, card_id, version),
        )
        row = _row(conn, card_id)
        if cur.rowcount != 1:
            raise Conflict(_card(row))
        _add_event(conn, row, actor, "edited", "", {"fields": sorted(clean)}, now)
        return _card(row)


def _is_repeat(conn: sqlite3.Connection, row: sqlite3.Row, to: str, action: str, actor: str,
               text: str, payload: dict) -> bool:
    """Whether this very change is the last thing that happened to the card:
    its answer got lost on the way and the caller asks again."""
    if row["status"] != to:
        return False
    last = conn.execute(
        "SELECT * FROM dev_card_events WHERE card_id = ? AND action <> 'progress' ORDER BY id DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    return bool(last) and (last["action"], last["actor"], last["text"], json.loads(last["payload_json"])) == (
        action, actor, text, payload)


def _move(card_id: str, actor: str, action: str, *, frm: tuple[str, ...], to: str, text: str = "",
          payload: dict | None = None, version: int | None = None, worker: str | None = None,
          sets: dict | None = None, require: tuple[str, ...] = ()) -> dict:
    """The only way a card changes status. `worker` must hold the card;
    `require` names fields that may not be empty."""
    payload = payload or {}
    now = int(time.time())
    values = {"status": to, "updated_at": now, **(sets or {})}
    where = f"id = ? AND status IN ({', '.join('?' for _ in frm)})"
    args: list[Any] = [card_id, *frm]
    if version is not None:
        where += " AND version = ?"
        args.append(version)
    if worker is not None:
        where += " AND claimed_by = ?"
        args.append(worker)
    with transaction() as conn:
        before = _row(conn, card_id)
        cur = conn.execute(
            f"UPDATE dev_cards SET {', '.join(f'{k} = ?' for k in values)}, version = version + 1 WHERE {where}",
            [*values.values(), *args],
        )
        if cur.rowcount != 1:
            if _is_repeat(conn, before, to, action, actor, text, payload):
                return _card(before)
            raise Conflict(_card(before))
        missing = [name for name in require if not before[name].strip()]
        if missing:
            raise ValueError(f"fill in before publishing: {', '.join(missing)}")
        row = _row(conn, card_id)
        _add_event(conn, row, actor, action, text, payload, now)
        return _card(row)


_UNCLAIMED = {"claimed_by": "", "claimed_at": None}


def publish(card_id: str, actor: str, version: int, signature: str) -> dict:
    signature = clean_signature(signature)
    return _move(card_id, actor, "published", frm=("draft",), to="todo", version=version,
                 payload={"signature": signature}, sets={"signature": signature},
                 require=("task", "allowed", "checks"))


def withdraw(card_id: str, actor: str) -> dict:
    return _move(card_id, actor, "withdrawn", frm=("todo",), to="draft", sets={"signature": ""})


def claim(card_id: str, actor: str, worker: str) -> dict:
    worker = clean_line("worker", worker)
    return _move(card_id, actor, "claimed", frm=("todo",), to="doing", payload={"worker": worker},
                 sets={"claimed_by": worker, "claimed_at": int(time.time()), "progress": 0, "eta_min": None,
                       "now_text": "", "progress_at": None})


def set_progress(card_id: str, actor: str, worker: str, progress: int, eta_min: int, now_text: str) -> dict:
    worker = clean_line("worker", worker)
    progress = clean_int("progress", progress, 0, 100)
    eta_min = clean_int("etaMin", eta_min, 0, 100_000)
    now_text = clean_line("now", now_text)
    return _move(card_id, actor, "progress", frm=("doing",), to="doing", worker=worker, text=now_text,
                 payload={"worker": worker, "progress": progress, "etaMin": eta_min},
                 sets={"progress": progress, "eta_min": eta_min, "now_text": now_text,
                       "progress_at": int(time.time())})


def block(card_id: str, actor: str, worker: str, question: str) -> dict:
    worker = clean_line("worker", worker)
    return _move(card_id, actor, "blocked", frm=("doing",), to="blocked", worker=worker,
                 text=clean_text("question", question, required=True), payload={"worker": worker})


def answer(card_id: str, actor: str, text: str, signature: str) -> dict:
    return _move(card_id, actor, "answered", frm=("blocked",), to="todo",
                 text=clean_text("text", text, required=True),
                 payload={"signature": clean_signature(signature)}, sets=_UNCLAIMED)


def submit(card_id: str, actor: str, worker: str, report: str, commits: list[str] | None = None) -> dict:
    worker = clean_line("worker", worker)
    commits = [clean_line("commit", c) for c in commits or []]
    if len(commits) > 200:
        raise ValueError("more than 200 commits")
    return _move(card_id, actor, "submitted", frm=("doing",), to="review", worker=worker,
                 text=clean_text("report", report, required=True),
                 payload={"worker": worker, "commits": commits},
                 sets={"progress": 100, "eta_min": 0, "progress_at": int(time.time())})


def review(card_id: str, actor: str, version: int, decision: str, text: str, signature: str = "") -> dict:
    text = clean_text("text", text, required=True)
    if decision == "approve":
        return _move(card_id, actor, "approved", frm=("review",), to="done", version=version, text=text,
                     sets={"done_at": int(time.time())})
    if decision == "rework":
        return _move(card_id, actor, "rework", frm=("review",), to="todo", version=version, text=text,
                     payload={"signature": clean_signature(signature)}, sets=_UNCLAIMED)
    raise ValueError("decision must be approve or rework")


def release(card_id: str, actor: str, reason: str) -> dict:
    return _move(card_id, actor, "released", frm=("doing",), to="todo",
                 text=clean_text("reason", reason, required=True), sets=_UNCLAIMED)


def cancel(card_id: str, actor: str, reason: str) -> dict:
    return _move(card_id, actor, "cancelled", frm=("draft", "todo", "blocked", "review"), to="cancelled",
                 text=clean_text("reason", reason, required=True), sets=_UNCLAIMED)
