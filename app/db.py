"""SQLite storage for LaneHub.

One database holds everything: lanes (bot identities + API keys), the merged
message history of every lane, per-lane poller state, and the chats each bot
has seen. Short-lived connections per operation keep things simple and safe
across asyncio tasks; WAL mode keeps readers and the writer out of each
other's way.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import time

from .config import settings

# Outgoing messages get synthetic update_ids in a high namespace so they never
# collide with real Telegram update_ids (32-bit ints) and sort after them.
# Since 0.5 a new outgoing row takes its hub-wide `seq` (a microsecond clock,
# ~1.7e15) as update_id: unique across lanes and never reused after a DB reset.
OUTGOING_BASE = 1_000_000_000_000_000

RESERVED_SLUGS = {"admin", "portal", "api", "health", "version", "static", "assets", "docs", "favicon.ico"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS lanes (
    slug TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    bot_token TEXT NOT NULL,
    bot_username TEXT NOT NULL DEFAULT '',
    api_key TEXT NOT NULL UNIQUE,
    webhook_secret TEXT NOT NULL,
    default_chat_id TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    receive_mode TEXT NOT NULL DEFAULT 'hub',
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    lane_slug TEXT NOT NULL,
    update_id INTEGER NOT NULL,
    message_id INTEGER,
    chat_id INTEGER,
    chat_title TEXT,
    from_user TEXT,
    text TEXT,
    date INTEGER NOT NULL DEFAULT 0,
    is_outgoing INTEGER NOT NULL DEFAULT 0,
    media TEXT,
    PRIMARY KEY (lane_slug, update_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(date);
CREATE TABLE IF NOT EXISTS lane_state (
    lane_slug TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT,
    PRIMARY KEY (lane_slug, key)
);
CREATE TABLE IF NOT EXISTS seen_chats (
    lane_slug TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    title TEXT,
    last_date INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (lane_slug, chat_id)
);
CREATE TABLE IF NOT EXISTS hub_state (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS lane_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_slug TEXT NOT NULL,
    ts INTEGER NOT NULL,
    level TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lane_logs ON lane_logs(lane_slug, id);
CREATE TABLE IF NOT EXISTS operator_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_slug TEXT NOT NULL,
    text TEXT NOT NULL,
    from_user TEXT,
    ts INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
);
CREATE INDEX IF NOT EXISTS idx_operator_inbox ON operator_inbox(lane_slug, status, id);
CREATE TABLE IF NOT EXISTS transcripts (
    file_unique_id TEXT PRIMARY KEY,
    lane_slug TEXT NOT NULL,
    file_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    duration INTEGER,
    status TEXT NOT NULL CHECK(status IN ('pending','done','failed','skipped')),
    text TEXT,
    language TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_try_at INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transcripts_pending ON transcripts(status, next_try_at, created_at);
CREATE TABLE IF NOT EXISTS secrets (
    id TEXT PRIMARY KEY,
    from_lane TEXT NOT NULL,
    to_lane TEXT NOT NULL,
    value TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_secrets_expires ON secrets(expires_at);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_slug TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_drafts ON drafts(lane_slug, status, id);
CREATE TABLE IF NOT EXISTS mcp_tickets (
    id TEXT PRIMARY KEY,
    lane_slug TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mcp_tickets_expires ON mcp_tickets(expires_at);
"""

# Keep at most this many log lines per lane (a rolling watcher-activity buffer).
LANE_LOG_CAP = 300


class _ClosingConnection(sqlite3.Connection):
    """Connection whose ``with`` block closes it after commit/rollback.

    Standard ``sqlite3.Connection.__exit__`` only finishes the transaction and
    leaves the file descriptor open until GC; closing here avoids leaking
    connections and Python 3.13+ ResourceWarnings while keeping explicit
    ``conn = db.connect()`` callers working unchanged.
    """

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


def connect() -> sqlite3.Connection:
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path, timeout=10, factory=_ClosingConnection)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        _ensure_columns(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Idempotent column adds for tables that predate a field (SQLite has no
    ADD COLUMN IF NOT EXISTS)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS transcripts ("
        "file_unique_id TEXT PRIMARY KEY, "
        "lane_slug TEXT NOT NULL, "
        "file_id TEXT NOT NULL, "
        "kind TEXT NOT NULL, "
        "duration INTEGER, "
        "status TEXT NOT NULL CHECK(status IN ('pending','done','failed','skipped')), "
        "text TEXT, "
        "language TEXT, "
        "error TEXT, "
        "attempts INTEGER NOT NULL DEFAULT 0, "
        "next_try_at INTEGER NOT NULL DEFAULT 0, "
        "created_at INTEGER NOT NULL, "
        "updated_at INTEGER NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_transcripts_pending ON transcripts(status, next_try_at, created_at)")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(lanes)")}
    if "receive_mode" not in cols:
        # 'hub' = the hub owns the bot's updates (webhook/polling); 'send_only' =
        # another system owns them and the hub must never touch the webhook.
        conn.execute("ALTER TABLE lanes ADD COLUMN receive_mode TEXT NOT NULL DEFAULT 'hub'")
    if "transport" not in cols:
        # 'telegram' = a bot in a Telegram chat; 'messenger' = a Facebook
        # Messenger group read and written by a browser extension (messenger.py).
        conn.execute("ALTER TABLE lanes ADD COLUMN transport TEXT NOT NULL DEFAULT 'telegram'")
    if "callback_webhook" not in cols:
        # Where presses on the lane's inline buttons are forwarded (https URL,
        # '' = nowhere), and the secret sent with them in X-LaneHub-Secret.
        conn.execute("ALTER TABLE lanes ADD COLUMN callback_webhook TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE lanes ADD COLUMN callback_secret TEXT NOT NULL DEFAULT ''")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(lane_logs)")}
    if "cost_usd" not in cols:
        conn.execute("ALTER TABLE lane_logs ADD COLUMN cost_usd REAL NOT NULL DEFAULT 0")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(operator_inbox)")}
    if "trusted" not in cols:
        # 1 = written by the lane's owner or in the operator's private chat
        conn.execute("ALTER TABLE operator_inbox ADD COLUMN trusted INTEGER NOT NULL DEFAULT 0")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
    if "media" not in cols:
        # JSON attachment descriptor (see telegram.extract_media); NULL for text.
        conn.execute("ALTER TABLE messages ADD COLUMN media TEXT")
    for col, decl in (("from_id", "INTEGER"), ("from_username", "TEXT"), ("from_is_bot", "INTEGER"),
                      ("reply_to_username", "TEXT")):  # author of the message this one replies to
        if col not in cols:
            conn.execute(f"ALTER TABLE messages ADD COLUMN {col} {decl}")
    if "history" not in cols:
        # 1 = read from a page's existing history (Messenger extension), not
        # said live: stored and shown, but never wakes the watcher.
        conn.execute("ALTER TABLE messages ADD COLUMN history INTEGER NOT NULL DEFAULT 0")
    if "seq" not in cols:
        # Hub-wide feed cursor. Existing rows are numbered in chronological
        # order; every new row takes a microsecond-clock value (see _next_seq),
        # which is far above any backfilled number.
        conn.execute("ALTER TABLE messages ADD COLUMN seq INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_seq ON messages(seq)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_chat_msg ON messages(chat_id, message_id)")
    conn.commit()
    # Keyed on the data, not on the column having just been added: 0.5.0
    # added the column but lost the backfill (uncommitted), so any row still
    # without a seq is numbered on the next start.
    if conn.execute("SELECT 1 FROM messages WHERE seq IS NULL LIMIT 1").fetchone():
        _backfill_seq(conn)


def _backfill_seq(conn: sqlite3.Connection) -> None:
    """Give every row without a seq one, in chronological order, in its own
    committed transaction. Copies of one Telegram message held by several
    lanes (same chat_id + message_id) share a seq — including a copy that
    already has one. New numbers continue the small backfilled range (below
    OUTGOING_BASE), so they stay under every clock-based seq."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        n = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM messages WHERE seq < ?", (OUTGOING_BASE,)
        ).fetchone()["m"]
        seq_of: dict[tuple, int] = {
            (r["chat_id"], r["message_id"]): r["seq"]
            for r in conn.execute(
                "SELECT chat_id, message_id, MIN(seq) AS seq FROM messages "
                "WHERE seq IS NOT NULL AND message_id IS NOT NULL GROUP BY chat_id, message_id"
            )
        }
        rows = conn.execute(
            "SELECT rowid, chat_id, message_id FROM messages WHERE seq IS NULL "
            "ORDER BY date, message_id, rowid"
        ).fetchall()
        for r in rows:
            key = (r["chat_id"], r["message_id"]) if r["message_id"] is not None else ("row", r["rowid"])
            if key not in seq_of:
                n += 1
                seq_of[key] = n
            conn.execute("UPDATE messages SET seq = ? WHERE rowid = ?", (seq_of[key], r["rowid"]))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _next_seq(conn: sqlite3.Connection) -> int:
    """Next hub-wide seq: a microsecond clock, bumped past the current max so it
    is strictly monotonic. Being clock-based, it keeps growing across a DB reset
    instead of restarting — clients that keep a local log never see an old id
    reused. Call inside a write transaction."""
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM messages").fetchone()
    return max(row["m"] + 1, time.time_ns() // 1000)


def new_api_key() -> str:
    return secrets.token_urlsafe(32)


def new_webhook_secret() -> str:
    return secrets.token_urlsafe(24)


def new_callback_secret() -> str:
    return secrets.token_urlsafe(32)


# --- hub state -----------------------------------------------------------


def chat_names() -> dict[str, str]:
    """Names the operator gave chats in the panel ({chat_id: name})."""
    with connect() as conn:
        rows = conn.execute("SELECT key, value FROM hub_state WHERE key LIKE 'chat_name:%'").fetchall()
    return {r["key"].split(":", 1)[1]: r["value"] for r in rows if r["value"]}


def set_chat_name(chat_id: str, name: str) -> None:
    """Empty name = back to the title Telegram reports."""
    set_hub_state(f"chat_name:{chat_id}", name.strip())


def get_hub_state(key: str) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM hub_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def set_hub_state(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO hub_state(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def session_secret() -> str:
    secret = get_hub_state("session_secret")
    if not secret:
        secret = secrets.token_urlsafe(32)
        set_hub_state("session_secret", secret)
    return secret


# --- lanes ---------------------------------------------------------------


def lane_to_dict(row: sqlite3.Row, include_secrets: bool = False) -> dict:
    d = {
        "slug": row["slug"],
        "title": row["title"],
        "botUsername": row["bot_username"],
        "defaultChatId": row["default_chat_id"],
        "enabled": bool(row["enabled"]),
        "transport": row["transport"],
        "createdAt": row["created_at"],
    }
    if include_secrets:
        d["apiKey"] = row["api_key"]
    return d


RECEIVE_MODES = ("hub", "send_only")


def create_lane(slug: str, title: str, bot_token: str, bot_username: str, default_chat_id: str,
                receive_mode: str = "hub", transport: str = "telegram") -> dict:
    with connect() as conn:
        conn.execute(
            "INSERT INTO lanes(slug, title, bot_token, bot_username, api_key, webhook_secret, "
            "default_chat_id, enabled, created_at, receive_mode, transport) VALUES(?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (
                slug,
                title,
                bot_token,
                bot_username,
                new_api_key(),
                new_webhook_secret(),
                default_chat_id,
                int(time.time()),
                receive_mode,
                transport,
            ),
        )
    return get_lane(slug)  # type: ignore[return-value]


def get_lane(slug: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM lanes WHERE slug = ?", (slug,)).fetchone()
        return dict(row) if row else None


def list_lanes() -> list[dict]:
    with connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM lanes ORDER BY created_at")]


def bot_lanes(bot_token: str) -> list[dict]:
    """Every lane that uses this bot token, oldest first. One bot can serve
    several lanes — one per chat — behind its single webhook."""
    with connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM lanes WHERE bot_token = ? ORDER BY created_at, rowid", (bot_token,)
        )]


def update_lane(slug: str, fields: dict) -> dict | None:
    allowed = {"title", "bot_token", "bot_username", "default_chat_id", "enabled", "receive_mode",
               "callback_webhook", "callback_secret"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if updates:
        cols = ", ".join(f"{k} = ?" for k in updates)
        with connect() as conn:
            conn.execute(f"UPDATE lanes SET {cols} WHERE slug = ?", (*updates.values(), slug))
    return get_lane(slug)


def rotate_lane_key(slug: str) -> str:
    key = new_api_key()
    with connect() as conn:
        conn.execute("UPDATE lanes SET api_key = ? WHERE slug = ?", (key, slug))
    set_lane_state(slug, "key_rotated_at", str(int(time.time())))
    return key


def delete_lane(slug: str) -> None:
    # Message history is intentionally kept — it is the team's chat archive.
    with connect() as conn:
        conn.execute("DELETE FROM lanes WHERE slug = ?", (slug,))
        conn.execute("DELETE FROM lane_state WHERE lane_slug = ?", (slug,))
        conn.execute("DELETE FROM lane_logs WHERE lane_slug = ?", (slug,))
        conn.execute("DELETE FROM secrets WHERE from_lane = ? OR to_lane = ?", (slug, slug))
        conn.execute("DELETE FROM drafts WHERE lane_slug = ?", (slug,))


# --- lane state (poll offsets) -------------------------------------------


def get_lane_state(slug: str, key: str) -> str | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT value FROM lane_state WHERE lane_slug = ? AND key = ?", (slug, key)
        ).fetchone()
        return row["value"] if row else None


def set_lane_state(slug: str, key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO lane_state(lane_slug, key, value) VALUES(?, ?, ?) "
            "ON CONFLICT(lane_slug, key) DO UPDATE SET value = excluded.value",
            (slug, key, value),
        )


def delete_lane_state(slug: str, key: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM lane_state WHERE lane_slug = ? AND key = ?", (slug, key))


# --- lane logs (watcher activity, rolling per lane) ----------------------


def add_lane_log(slug: str, level: str, message: str, ts: int, cost_usd: float = 0.0) -> None:
    """Append one watcher log line for a lane and trim to the last LANE_LOG_CAP."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO lane_logs(lane_slug, ts, level, message, cost_usd) VALUES(?, ?, ?, ?, ?)",
            (slug, ts, (level or "info")[:16], message[:2000], float(cost_usd or 0)),
        )
        conn.execute(
            "DELETE FROM lane_logs WHERE lane_slug = ? AND id NOT IN "
            "(SELECT id FROM lane_logs WHERE lane_slug = ? ORDER BY id DESC LIMIT ?)",
            (slug, slug, LANE_LOG_CAP),
        )


def query_lane_logs(slug: str, limit: int = 200) -> list[dict]:
    """Most-recent-first log lines for a lane."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT ts, level, message, cost_usd FROM lane_logs WHERE lane_slug = ? "
            "ORDER BY id DESC LIMIT ?",
            (slug, max(1, min(limit, LANE_LOG_CAP))),
        ).fetchall()
    return [dict(r) for r in rows]


def spend_windows(slug: str | None, now: int) -> dict:
    """Rolling cost + request count over the last 5h and 7d. `slug=None` sums
    across ALL lanes (the account-wide view — the 5h/weekly limit is shared by
    every bot that runs on the same claude login). Only rows carrying a cost are
    counted as requests, so pure 'mention'/'reset' lines don't inflate the count."""
    h5, week = now - 5 * 3600, now - 7 * 86400
    where = "cost_usd > 0" + ("" if slug is None else " AND lane_slug = ?")
    args_h5 = ([h5] if slug is None else [h5, slug])
    args_wk = ([week] if slug is None else [week, slug])
    with connect() as conn:
        def agg(since_args, since_sql):
            r = conn.execute(
                f"SELECT COALESCE(SUM(cost_usd),0) AS usd, COUNT(*) AS n "
                f"FROM lane_logs WHERE ts >= ? AND {where}", since_args,
            ).fetchone()
            return {"usd": round(r["usd"], 4), "requests": r["n"]}
        return {"h5": agg(args_h5, h5), "week": agg(args_wk, week)}


# --- operator inbox (operator -> bot session, private two-way channel) ----


def add_operator_msg(lane_slug: str, text: str, from_user: str, ts: int, trusted: bool = False) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO operator_inbox(lane_slug, text, from_user, ts, trusted) VALUES(?, ?, ?, ?, ?)",
            (lane_slug, text[:4000], from_user or "operator", ts, int(trusted)),
        )


def next_operator_msg(lane_slug: str) -> dict | None:
    """Oldest unhandled operator message for a lane."""
    with connect() as conn:
        r = conn.execute(
            "SELECT id, text, from_user, ts, trusted FROM operator_inbox "
            "WHERE lane_slug = ? AND status = 'pending' ORDER BY id LIMIT 1",
            (lane_slug,),
        ).fetchone()
    return dict(r) if r else None


def mark_operator_done(lane_slug: str, msg_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE operator_inbox SET status = 'done' WHERE lane_slug = ? AND id = ?",
            (lane_slug, msg_id),
        )


# --- one-time secrets (lane -> lane, never posted to the chat) ------------


def _purge_expired_secrets(conn: sqlite3.Connection, now: int) -> None:
    conn.execute("DELETE FROM secrets WHERE expires_at <= ?", (now,))


def create_secret(from_lane: str, to_lane: str, value: str, note: str, ttl_seconds: int) -> dict:
    """Store a secret only `to_lane` can read, once. The chat gets just the id."""
    now = int(time.time())
    sid = secrets.token_urlsafe(18)
    with connect() as conn:
        _purge_expired_secrets(conn, now)
        conn.execute(
            "INSERT INTO secrets(id, from_lane, to_lane, value, note, created_at, expires_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (sid, from_lane, to_lane, value, note, now, now + ttl_seconds),
        )
    return {"id": sid, "expires_at": now + ttl_seconds}


def take_secret(to_lane: str, sid: str) -> dict | None:
    """Read-and-delete. None when the id is unknown, expired, already read, or
    meant for another lane (that lane's copy stays untouched)."""
    now = int(time.time())
    with connect() as conn:
        _purge_expired_secrets(conn, now)
        row = conn.execute(
            "SELECT from_lane, value, note, created_at FROM secrets WHERE id = ? AND to_lane = ?",
            (sid, to_lane),
        ).fetchone()
        if not row:
            return None
        # rowcount guards against two readers racing for the same id.
        if conn.execute("DELETE FROM secrets WHERE id = ? AND to_lane = ?", (sid, to_lane)).rowcount != 1:
            return None
    return dict(row)


# --- MCP one-time links ----------------------------------------------------


def create_ticket(lane_slug: str, kind: str, payload: dict, ttl_seconds: int) -> dict:
    """A one-time link for the MCP server: lets the agent move bytes between
    its own disk and the hub (upload a file, download an attachment or a
    secret) without the lane key. Bound to one lane and one action."""
    now = int(time.time())
    tid = secrets.token_urlsafe(24)
    with connect() as conn:
        conn.execute("DELETE FROM mcp_tickets WHERE expires_at <= ?", (now,))
        conn.execute(
            "INSERT INTO mcp_tickets(id, lane_slug, kind, payload, expires_at) VALUES(?, ?, ?, ?, ?)",
            (tid, lane_slug, kind, json.dumps(payload), now + ttl_seconds),
        )
    return {"id": tid, "expires_at": now + ttl_seconds}


def take_ticket(lane_slug: str, tid: str, kind: str) -> dict | None:
    """Use a ticket up: its payload, or None when it is unknown, expired,
    already used, of another lane or meant for another action."""
    now = int(time.time())
    with connect() as conn:
        conn.execute("DELETE FROM mcp_tickets WHERE expires_at <= ?", (now,))
        row = conn.execute(
            "SELECT payload FROM mcp_tickets WHERE id = ? AND lane_slug = ? AND kind = ?",
            (tid, lane_slug, kind),
        ).fetchone()
        if not row:
            return None
        if conn.execute("DELETE FROM mcp_tickets WHERE id = ?", (tid,)).rowcount != 1:
            return None
    return json.loads(row["payload"])


# --- messages ------------------------------------------------------------


def store_message(
    lane_slug: str,
    update_id: int | None,
    message_id: int | None,
    chat_id: int | None,
    chat_title: str | None,
    from_user: str,
    text: str,
    date: int,
    is_outgoing: bool = False,
    media: dict | None = None,
    from_id: int | None = None,
    from_username: str | None = None,
    from_is_bot: bool | None = None,
    reply_to_username: str | None = None,
    history: bool = False,
) -> dict:
    """Insert (or refresh, on a redelivered update) one message row.

    `seq` is shared by every lane's copy of the same Telegram message (same
    chat_id + message_id), so the merged feed can page by seq without handing
    the same message out twice. `update_id=None` (an outgoing send) takes the
    new seq as its synthetic update_id. Returns {"seq", "updateId"}."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        seq = None
        existing = conn.execute(
            "SELECT seq FROM messages WHERE lane_slug = ? AND update_id = ?", (lane_slug, update_id)
        ).fetchone() if update_id is not None else None
        if existing and existing["seq"] is not None:
            seq = existing["seq"]
        elif chat_id is not None and message_id is not None:
            twin = conn.execute(
                "SELECT seq FROM messages WHERE chat_id = ? AND message_id = ? AND seq IS NOT NULL LIMIT 1",
                (chat_id, message_id),
            ).fetchone()
            seq = twin["seq"] if twin else None
        if seq is None:
            seq = _next_seq(conn)
        if update_id is None:
            update_id = max(seq, OUTGOING_BASE)
        conn.execute(
            "INSERT INTO messages (lane_slug, update_id, message_id, chat_id, chat_title, from_user, text, date, "
            "is_outgoing, media, from_id, from_username, from_is_bot, reply_to_username, seq, history) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(lane_slug, update_id) DO UPDATE SET message_id = excluded.message_id, "
            "chat_id = excluded.chat_id, chat_title = excluded.chat_title, from_user = excluded.from_user, "
            "text = excluded.text, date = excluded.date, is_outgoing = excluded.is_outgoing, "
            "media = excluded.media, from_id = excluded.from_id, from_username = excluded.from_username, "
            "from_is_bot = excluded.from_is_bot, reply_to_username = excluded.reply_to_username, seq = excluded.seq, "
            "history = excluded.history",
            (lane_slug, update_id, message_id, chat_id, chat_title, from_user, text, date, int(is_outgoing),
             json.dumps(media, ensure_ascii=False) if media else None,
             from_id, from_username, None if from_is_bot is None else int(from_is_bot), reply_to_username, seq,
             int(history)),
        )
        if chat_id is not None:
            conn.execute(
                "INSERT INTO seen_chats(lane_slug, chat_id, title, last_date) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(lane_slug, chat_id) DO UPDATE SET "
                "title = excluded.title, last_date = MAX(last_date, excluded.last_date)",
                (lane_slug, chat_id, chat_title or "", date),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"seq": seq, "updateId": update_id}


def max_incoming_update_id(lane_slug: str) -> int:
    """Highest update_id among incoming (real Telegram) messages, ignoring the
    high-namespace synthetic ids of the lane's own sends. 0 if none yet.

    Used to seed the wake cursor 'from now' so enabling wake never replays
    historical @mentions."""
    with connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(update_id), 0) AS m FROM messages "
            "WHERE lane_slug = ? AND is_outgoing = 0 AND update_id < ?",
            (lane_slug, OUTGOING_BASE),
        ).fetchone()
        return row["m"]


def _format_message_text(
    raw_text: str,
    kind: str,
    status: str | None,
    transcript: str | None,
    duration: int | None,
) -> str:
    if kind == "voice":
        kind_label = "voice"
        prefix = "[voice]"
    elif kind == "audio":
        kind_label = "audio"
        prefix = "[audio]"
    elif kind == "video_note":
        kind_label = "video note"
        prefix = "[video note]"
    else:
        return raw_text

    caption = ""
    if raw_text.startswith(prefix):
        caption = raw_text[len(prefix):].strip()
    else:
        caption = raw_text.strip()

    dur_str = f" {duration // 60}:{duration % 60:02d}" if (duration is not None and duration >= 0) else ""

    if status == "done":
        tag = f"[{kind_label}{dur_str}]"
        t_text = (transcript or "").strip()
        body = f"{tag} {t_text}".strip() if t_text else tag
        return f"{body}\n{caption}" if caption else body
    elif status == "pending":
        tag = f"[{kind_label}{dur_str} · transcribing…]"
        return f"{tag}\n{caption}" if caption else tag
    else:
        return raw_text


def _msg_to_dict(r: sqlite3.Row) -> dict:
    media = json.loads(r["media"]) if r["media"] else None
    res = {
        "lane": r["lane_slug"],
        "updateId": r["update_id"],
        "messageId": r["message_id"],
        "chatId": r["chat_id"],
        "chatTitle": r["chat_title"],
        "from": r["from_user"],
        "text": r["text"],
        "date": r["date"],
        "outgoing": bool(r["is_outgoing"]),
        "fromId": r["from_id"],
        "fromUsername": r["from_username"],
        "fromIsBot": None if r["from_is_bot"] is None else bool(r["from_is_bot"]),
        "replyToUsername": r["reply_to_username"],
        "media": media,
        "seq": r["seq"],
    }
    if r["history"]:
        res["history"] = True  # read from the page's past, never a wake
    is_transcribable = bool(media and media.get("kind") in ("voice", "audio", "video_note"))
    if is_transcribable:
        r_keys = r.keys()
        status = r["transcript_status"] if "transcript_status" in r_keys else None
        transcript = r["transcript_text"] if "transcript_text" in r_keys else None
        duration = r["transcript_duration"] if "transcript_duration" in r_keys else None
        if duration is None and media:
            duration = media.get("duration")
        res["transcript"] = transcript
        res["transcriptStatus"] = status
        res["text"] = _format_message_text(r["text"] or "", media.get("kind", ""), status, transcript, duration)
    return res


def query_messages(lane_slug: str, since: int, limit: int, order: str) -> list[dict]:
    direction = "DESC" if order == "desc" else "ASC"
    sql = (
        "SELECT m.*, t.status AS transcript_status, t.text AS transcript_text, "
        "t.language AS transcript_language, t.duration AS transcript_duration "
        "FROM messages m "
        "LEFT JOIN transcripts t ON t.file_unique_id = json_extract(m.media, '$.fileUniqueId') "
        f"WHERE m.lane_slug = ? AND m.update_id > ? "
        f"ORDER BY m.update_id {direction} LIMIT ?"
    )
    with connect() as conn:
        rows = conn.execute(sql, (lane_slug, since, limit)).fetchall()
        return [_msg_to_dict(r) for r in rows]


def query_feed(
    since_date: int,
    limit: int,
    order: str,
    chat_id: int | None = None,
    prefer_lane: str | None = None,
    after: int | None = None,
    visible_to: tuple[str, str] | None = None,
) -> list[dict]:
    """Merged feed across every lane, one row per Telegram message.

    Human messages are captured by every bot in the chat (each under its own
    update_id) but share one `seq`, so rows are deduped by seq. Each bot's own
    outgoing rows exist only in its lane and survive the merge. Sorted by seq
    (hub ingest order; update_ids are per-bot and not comparable across lanes).

    `after` pages by seq (seq > after); `since_date` is the legacy date filter.

    `prefer_lane` picks the requesting lane's copy of a duplicated message:
    Telegram file_ids are per-bot, so that copy's `media.fileId` is the one
    the lane's own /file endpoint can download.

    `visible_to=(lane_slug, bound_chat_id)` restricts the feed to what that lane
    may read: its bound chat (every lane's rows there) plus its OWN private chats
    (chat_id > 0 — a user's DM with that bot). Other lanes' DMs and chats the
    lane is not bound to never leak in. None = everything (admin view).
    """
    where = ["date > ?"]
    params: list = [since_date]
    if after is not None:
        where.append("seq > ?")
        params.append(after)
    if chat_id is not None:
        where.append("chat_id = ?")
        params.append(chat_id)
    if visible_to is not None:
        lane_slug, bound = visible_to
        try:
            bound_id = int(bound)
        except (TypeError, ValueError):
            bound_id = None  # unbound lane: only its own DMs
        where.append("(chat_id = ? OR (lane_slug = ? AND chat_id > 0))")
        params += [bound_id, lane_slug]
    direction = "DESC" if order == "desc" else "ASC"
    sql = (
        "SELECT m.*, t.status AS transcript_status, t.text AS transcript_text, "
        "t.language AS transcript_language, t.duration AS transcript_duration "
        "FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY COALESCE(seq, -rowid) "
        "ORDER BY (lane_slug = ?) DESC, lane_slug) AS rn "
        f"FROM messages WHERE {' AND '.join(where)}) m "
        "LEFT JOIN transcripts t ON t.file_unique_id = json_extract(m.media, '$.fileUniqueId') "
        "WHERE m.rn = 1 "
        f"ORDER BY m.seq {direction} LIMIT ?"
    )
    with connect() as conn:
        rows = conn.execute(sql, [prefer_lane or "", *params, limit]).fetchall()
    return [_msg_to_dict(r) for r in rows]


def migrate_chat(old_chat_id: int, new_chat_id: int) -> list[str]:
    """A basic group was upgraded to a supergroup (Telegram changes its id).
    Rebind lanes bound to the old id and carry the history over, or the feed
    (filtered by the bound chat) loses it; returns the rebound slugs. The chat's
    boards move too, whether or not the Boards module is on now. Lanes
    remember the move as `chat_moved`, so agents still sending the old id work.

    The supergroup numbers messages from 1 again, so old message ids are
    negated: left as they are, a new message would match an old row in
    store_message and inherit its seq, and cursors would skip it."""
    from .boards import store as boards_store  # it imports this module

    with connect() as conn:
        rows = conn.execute(
            "SELECT slug FROM lanes WHERE default_chat_id = ?", (str(old_chat_id),)
        ).fetchall()
        conn.execute(
            "UPDATE lanes SET default_chat_id = ? WHERE default_chat_id = ?",
            (str(new_chat_id), str(old_chat_id)),
        )
        conn.execute(
            "UPDATE messages SET chat_id = ?, message_id = -ABS(message_id) WHERE chat_id = ?",
            (new_chat_id, old_chat_id),
        )
        conn.executemany(
            "INSERT INTO lane_state(lane_slug, key, value) VALUES(?, 'chat_moved', ?) "
            "ON CONFLICT(lane_slug, key) DO UPDATE SET value = excluded.value",
            [(r["slug"], f"{old_chat_id} {new_chat_id}") for r in rows],
        )
        boards_store.move_chat(conn, str(old_chat_id), str(new_chat_id))
    return [r["slug"] for r in rows]


def resolve_media_file(lane_slug: str, file_id: str, bound_chat: str = "") -> tuple[str, str]:
    """Map a file_id seen in the feed onto (lane whose bot downloads it, file_id).

    A file_id is only valid for the bot that received the update. The merged
    feed may hand the agent another lane's copy of the same message, so when
    `file_id` isn't ours: use our own row for the same (chat, message) if we
    have one; otherwise — the other lane's bot alone saw the message, or the
    chat is a basic group where every bot numbers messages its own way —
    download it with the bot of the lane that recorded it, provided that row
    is in `bound_chat`, the chat the asking lane is bound to. Falls back to
    (lane_slug, file_id) unchanged."""
    pattern = f'%"fileId": "{file_id}"%'
    with connect() as conn:
        own = conn.execute(
            "SELECT 1 FROM messages WHERE lane_slug = ? AND media LIKE ?", (lane_slug, pattern),
        ).fetchone()
        if own:
            return lane_slug, file_id
        other = conn.execute(
            "SELECT lane_slug, chat_id, message_id FROM messages WHERE media LIKE ? ORDER BY message_id IS NULL",
            (pattern,),
        ).fetchone()
        if not other:
            return lane_slug, file_id
        if other["message_id"] is not None:
            mine = conn.execute(
                "SELECT media FROM messages WHERE lane_slug = ? AND chat_id = ? AND message_id = ? "
                "AND media IS NOT NULL",
                (lane_slug, other["chat_id"], other["message_id"]),
            ).fetchone()
            if mine and json.loads(mine["media"]).get("fileId"):
                return lane_slug, json.loads(mine["media"])["fileId"]
        if bound_chat and str(other["chat_id"]) == bound_chat.strip():
            return other["lane_slug"], file_id
        return lane_slug, file_id


def count_messages(lane_slug: str | None = None) -> int:
    with connect() as conn:
        if lane_slug:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE lane_slug = ?", (lane_slug,)
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()
        return row["c"]


def seen_chats(lane_slug: str | list[str] | None = None) -> list[dict]:
    """Chats seen by one lane, by several (a list of slugs — e.g. every lane
    of one bot), or by the whole hub (None)."""
    with connect() as conn:
        if lane_slug:
            slugs = [lane_slug] if isinstance(lane_slug, str) else list(lane_slug)
            rows = conn.execute(
                "SELECT chat_id, title, MAX(last_date) AS last_date FROM seen_chats "
                f"WHERE lane_slug IN ({', '.join('?' * len(slugs))}) GROUP BY chat_id ORDER BY last_date DESC",
                slugs,
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT chat_id, title, MAX(last_date) AS last_date FROM seen_chats "
                "GROUP BY chat_id ORDER BY last_date DESC"
            ).fetchall()
        return [
            {"chatId": r["chat_id"], "title": r["title"], "lastDate": r["last_date"]} for r in rows
        ]


def seen_chats_with_lanes() -> list[dict]:
    """Every chat seen hub-wide, newest first, with the slugs of the lanes that saw it."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT chat_id, title, MAX(last_date) AS last_date, GROUP_CONCAT(DISTINCT lane_slug) AS lanes "
            "FROM seen_chats GROUP BY chat_id ORDER BY last_date DESC"
        ).fetchall()
        return [
            {"chatId": r["chat_id"], "title": r["title"], "lastDate": r["last_date"],
             "lanes": sorted((r["lanes"] or "").split(",")) if r["lanes"] else []}
            for r in rows
        ]


# --- speech-to-text transcripts ------------------------------------------


def enqueue_transcript(
    file_unique_id: str,
    lane_slug: str,
    file_id: str,
    kind: str,
    duration: int | None = None,
    status: str = "pending",
    error: str | None = None,
) -> bool:
    """Insert a transcript row (INSERT OR IGNORE). Returns True if a new row was inserted."""
    now = int(time.time())
    with connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO transcripts ("
            "file_unique_id, lane_slug, file_id, kind, duration, status, "
            "text, language, error, attempts, next_try_at, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, 0, 0, ?, ?)",
            (file_unique_id, lane_slug, file_id, kind, duration, status, error, now, now),
        )
        return cur.rowcount > 0


def requeue_transcript(file_unique_id: str) -> None:
    """Give a failed (or empty `done`) transcript a fresh set of attempts (an explicit retry)."""
    with connect() as conn:
        conn.execute(
            "UPDATE transcripts SET status = 'pending', attempts = 0, next_try_at = 0, error = NULL, "
            "text = NULL, updated_at = ? WHERE file_unique_id = ? "
            "AND (status = 'failed' OR (status = 'done' AND TRIM(COALESCE(text, '')) = ''))",
            (int(time.time()), file_unique_id),
        )


def get_transcript(file_unique_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM transcripts WHERE file_unique_id = ?", (file_unique_id,)
        ).fetchone()
        return dict(row) if row else None


def get_next_pending_transcript(now: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM transcripts WHERE status = 'pending' AND next_try_at <= ? "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (now,),
        ).fetchone()
        return dict(row) if row else None


def update_transcript_done(file_unique_id: str, text: str, language: str | None = None) -> None:
    now = int(time.time())
    with connect() as conn:
        conn.execute(
            "UPDATE transcripts SET status = 'done', text = ?, language = ?, error = NULL, updated_at = ? "
            "WHERE file_unique_id = ?",
            (text, language, now, file_unique_id),
        )


def update_transcript_retry(file_unique_id: str, attempts: int, next_try_at: int, error: str) -> None:
    now = int(time.time())
    with connect() as conn:
        conn.execute(
            "UPDATE transcripts SET attempts = ?, next_try_at = ?, error = ?, updated_at = ? "
            "WHERE file_unique_id = ?",
            (attempts, next_try_at, error, now, file_unique_id),
        )


def update_transcript_failed(file_unique_id: str, attempts: int, error: str) -> None:
    now = int(time.time())
    with connect() as conn:
        conn.execute(
            "UPDATE transcripts SET status = 'failed', attempts = ?, error = ?, updated_at = ? "
            "WHERE file_unique_id = ?",
            (attempts, error, now, file_unique_id),
        )


def list_transcripts(status: str | None = None, limit: int = 50) -> list[dict]:
    limit = max(1, min(limit, 200))
    with connect() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM transcripts WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM transcripts ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]


def find_media_message(file_id: str, lane_slug: str | None = None, chat_id: str | None = None) -> dict | None:
    """A stored message whose media is `file_id`. With `lane_slug`, only a
    row of that lane or (with `chat_id`) of that chat counts — the same file
    can sit in several lanes' rows (Messenger file ids are content hashes)."""
    pattern = f'%"fileId": "{file_id}"%'
    sql = "SELECT * FROM messages WHERE media LIKE ?"
    args: list = [pattern]
    if lane_slug is not None:
        sql += " AND (lane_slug = ? OR CAST(chat_id AS TEXT) = ?)"
        args += [lane_slug, chat_id or ""]
    with connect() as conn:
        row = conn.execute(sql + " ORDER BY message_id IS NULL LIMIT 1", args).fetchone()
        return dict(row) if row else None


def backfill_transcripts(since_ts: int, max_seconds: int = 900) -> int:
    """Enqueue stored voice/audio/video_note messages since since_ts without a transcript row.
    Returns count of newly queued rows."""
    now = int(time.time())
    queued = 0
    with connect() as conn:
        rows = conn.execute(
            "SELECT lane_slug, media FROM messages WHERE date >= ? AND media IS NOT NULL "
            "ORDER BY date ASC",
            (since_ts,),
        ).fetchall()
        for r in rows:
            try:
                media = json.loads(r["media"])
            except Exception:
                continue
            kind = media.get("kind")
            if kind not in ("voice", "audio", "video_note"):
                continue
            fuid = media.get("fileUniqueId")
            fid = media.get("fileId")
            if not fuid or not fid:
                continue
            size = media.get("size")
            duration = media.get("duration")
            status = "pending"
            error = None
            if size and size > 20 * 1024 * 1024:
                status = "skipped"
                error = "file size exceeds 20 MB limit"
            elif duration is not None and duration > max_seconds:
                status = "skipped"
                error = f"media duration ({duration}s) exceeds maximum ({max_seconds}s)"
            cur = conn.execute(
                "INSERT OR IGNORE INTO transcripts ("
                "file_unique_id, lane_slug, file_id, kind, duration, status, "
                "text, language, error, attempts, next_try_at, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, 0, 0, ?, ?)",
                (fuid, r["lane_slug"], fid, kind, duration, status, error, now, now),
            )
            if cur.rowcount > 0:
                queued += 1
        conn.commit()
    return queued


# --- Messenger drafts ----------------------------------------------------
#
# A Messenger lane cannot post by itself: /send queues the text here, the
# browser extension types it into the chat's message box and a person
# presses Send. Statuses: pending -> filled (in the box) -> sent (seen in the
# chat) | dismissed (the person threw it away).

DRAFT_STATUSES = ("pending", "filled", "sent", "dismissed")


def create_draft(lane_slug: str, text: str) -> dict:
    now = int(time.time())
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO drafts(lane_slug, text, status, created_at, updated_at) VALUES(?, ?, 'pending', ?, ?)",
            (lane_slug, text, now, now),
        )
        draft_id = cur.lastrowid
    return {"id": draft_id, "text": text, "status": "pending", "createdAt": now, "updatedAt": now}


def list_drafts(lane_slug: str, statuses: tuple[str, ...] = ("pending", "filled"), limit: int = 20) -> list[dict]:
    marks = ", ".join("?" for _ in statuses)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM drafts WHERE lane_slug = ? AND status IN ({marks}) ORDER BY id LIMIT ?",
            (lane_slug, *statuses, limit),
        ).fetchall()
    return [{"id": r["id"], "text": r["text"], "status": r["status"],
             "createdAt": r["created_at"], "updatedAt": r["updated_at"]} for r in rows]


def get_draft(lane_slug: str, draft_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM drafts WHERE lane_slug = ? AND id = ?", (lane_slug, draft_id)).fetchone()
    return {"id": row["id"], "text": row["text"], "status": row["status"]} if row else None


def set_draft_status(lane_slug: str, draft_id: int, status: str) -> bool:
    """Move an open draft (pending/filled) on. A sent or dismissed draft
    stays as it is: a late "filled" must not bring it back. False when
    there is no such open draft."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE drafts SET status = ?, updated_at = ? WHERE lane_slug = ? AND id = ? "
            "AND status IN ('pending', 'filled')",
            (status, int(time.time()), lane_slug, draft_id),
        )
        return cur.rowcount > 0


def existing_message(lane_slug: str, chat_id: int, message_id: int) -> dict | None:
    """The lane's row for one chat message, if it has been stored already."""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM messages WHERE lane_slug = ? AND chat_id = ? AND message_id = ?",
            (lane_slug, chat_id, message_id),
        ).fetchone()
        return dict(row) if row else None
