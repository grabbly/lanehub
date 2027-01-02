"""Per-lane public API: what agents and scripts call.

    POST /{lane}/send      — send a message as this lane's bot
    POST /{lane}/sendFile  — upload a file (photo/document) as this lane's bot
    GET  /{lane}/messages  — this lane's history (humans + own sends)
    GET  /{lane}/feed      — the WHOLE chat merged across all lanes
    GET  /{lane}/file/{id} — download a chat attachment (photo, document…)
    POST /{lane}/secret    — hand a key/password to another lane, once
    GET  /{lane}/secret/{id} — read (and destroy) a secret handed to this lane
    GET  /{lane}/info      — lane diagnostics
    POST /{lane}/webhook   — Telegram push receiver (secret-token auth)
    /{lane}/messenger/...  — the browser extension of a Messenger lane (messenger.py)

Auth: X-Bridge-Token header must equal the lane's API key (except /webhook,
which Telegram authenticates with X-Telegram-Bot-Api-Secret-Token).
"""
from __future__ import annotations

import json
import logging
import secrets as pysecrets
import time

from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field, model_validator

from . import db, meet, messenger, operator, stt, telegram
from .autopilot import (
    AUTO_PREFIX,
    get_autopilot_state,
    handle_incoming_update_commands,
    is_autopilot_command,
    is_autopilot_on,
    is_owner,
    record_outgoing,
    set_autopilot_off,
    set_autopilot_on,
)
from .config import settings
from .runtime import (
    canonicalize_binding,
    chat_gone,
    clear_chat_gone,
    handle_callback_query,
    ingest_update,
    is_chat_gone_error,
    mark_chat_gone,
    runtime,
    webhook_lost,
)

LOG = logging.getLogger("lanehub.bridge")

router = APIRouter()


def _lane_or_404(lane_slug: str) -> dict:
    lane = db.get_lane(lane_slug)
    if not lane:
        raise HTTPException(status_code=404, detail="unknown lane")
    return lane


def _auth_lane(lane_slug: str, token: str) -> dict:
    lane = _lane_or_404(lane_slug)
    if not token or not pysecrets.compare_digest(token, lane["api_key"]):
        raise HTTPException(status_code=401, detail="invalid bridge token")
    if not lane["enabled"]:
        raise HTTPException(status_code=403, detail="lane is disabled")
    return lane


ParseMode = Literal["HTML", "MarkdownV2"]

# Inline keyboard limits: Telegram allows 8 buttons per row and 100 in all;
# callback_data is 1-64 bytes.
BUTTON_ROWS_MAX = 10
BUTTONS_PER_ROW_MAX = 8
CALLBACK_DATA_MAX = 64


class InlineButton(BaseModel):
    """One inline button: `callbackData` (a press is forwarded to the lane's
    callback webhook) or `url` (opens a link) — exactly one of the two."""
    text: str = Field(min_length=1, max_length=64)
    callback_data: str | None = Field(default=None, alias="callbackData")
    url: str | None = Field(default=None, max_length=2048)

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @model_validator(mode="after")
    def _one_action(self) -> "InlineButton":
        if (self.callback_data is None) == (self.url is None):
            raise ValueError("a button needs exactly one of callbackData or url")
        if self.callback_data is not None and not 1 <= len(self.callback_data.encode("utf-8")) <= CALLBACK_DATA_MAX:
            raise ValueError(f"callbackData must be 1-{CALLBACK_DATA_MAX} bytes of UTF-8")
        if self.url is not None:
            parts = urlsplit(self.url)
            if parts.scheme not in ("http", "https") or not parts.netloc or any(c.isspace() for c in self.url):
                raise ValueError("button url must be an http(s) URL")
        return self

    def to_telegram(self) -> dict:
        return {"text": self.text, "callback_data": self.callback_data, "url": self.url}


ButtonRow = Annotated[list[InlineButton], Field(min_length=1, max_length=BUTTONS_PER_ROW_MAX)]


class SendRequest(BaseModel):
    text: str = Field(min_length=1, max_length=64000)
    chat_id: str | None = Field(default=None, alias="chatId")
    parse_mode: ParseMode | None = Field(default=None, alias="parseMode")
    reply_to_message_id: int | None = Field(default=None, alias="replyToMessageId")
    disable_web_page_preview: bool = Field(default=False, alias="disableWebPagePreview")
    disable_notification: bool = Field(default=False, alias="disableNotification")
    # Rows of inline buttons under the message (on its last part when long).
    buttons: list[ButtonRow] | None = Field(default=None, min_length=1, max_length=BUTTON_ROWS_MAX)

    model_config = {"populate_by_name": True}

    def keyboard(self) -> list[list[dict]] | None:
        """`buttons` in Bot API shape, for perform_send."""
        return [[b.to_telegram() for b in row] for row in self.buttons] if self.buttons else None


def bound_chat(lane: dict, chat_id: str | None) -> str:
    """The one chat this lane may post to. A lane is bound to exactly ONE chat
    (its `default_chat_id`) — no hub-wide fallback. This is what stops a bot
    whose account sits in several chats from silently posting into the wrong
    one. An unbound lane refuses to send (503); a request that names a
    different chat is a hard 403 (a loud signal that a key was pasted for the
    wrong lane)."""
    bound = (lane["default_chat_id"] or "").strip()
    if not bound:
        raise HTTPException(
            status_code=503,
            detail="lane is not bound to a chat yet — bind it to a Telegram chat in the admin panel",
        )
    requested = (chat_id or "").strip()
    alias = (db.get_lane_state(lane["slug"], "chat_alias") or "").strip()
    if alias and requested.lower() == alias.lower():
        requested = bound  # the @handle this lane was bound by before it became numeric
    if (db.get_lane_state(lane["slug"], "chat_moved") or "").split() == [requested, bound]:
        requested = bound  # the id this chat had before it became a supergroup
    if requested and requested != bound:
        raise HTTPException(
            status_code=403,
            detail=f"lane '{lane['slug']}' is bound to chat {bound} and cannot post to {requested}",
        )
    return bound


def _send_failed(lane: dict, exc: telegram.TelegramError) -> HTTPException:
    """Remember the failure for /info and turn it into a 502."""
    db.set_lane_state(lane["slug"], "last_send_error", f"{int(time.time())} {exc}")
    if is_chat_gone_error(exc):
        mark_chat_gone(lane["slug"], str(exc))
    return HTTPException(status_code=502, detail=str(exc))


async def _follow_upgrade(target: str, call):
    """Run `call(chat_id)`, a send to the lane's chat. If Telegram answers that
    the group became a supergroup, rebind to the id it names and send once more:
    the hub gets no service message about it when the lane was bound after the
    upgrade or the bot wasn't receiving then. A refused send posted nothing, so
    repeating it can't post twice."""
    try:
        return await call(target)
    except telegram.TelegramError as exc:
        moved = telegram.migrated_to(exc)
        if not moved:
            raise
        slugs = db.migrate_chat(int(target), int(moved))
        LOG.info("chat %s migrated to %s (send refused); rebound lanes %s", target, moved, slugs)
        return await call(str(moved))


_record_outgoing = record_outgoing


async def perform_send(
    lane: dict,
    text: str,
    chat_id: str | None,
    parse_mode: str | None = None,
    reply_to: int | None = None,
    disable_preview: bool = False,
    silent: bool = False,
    buttons: list[list[dict]] | None = None,
) -> dict:
    """Send text as the lane's bot to its bound chat, splitting long text into
    <=4000-char parts (a reply goes on the first part only, `buttons` — rows
    of Bot API inline buttons — on the last).

    A Messenger lane can't post by itself: the text becomes a draft that the
    browser extension types into the chat, and a person sends it."""
    target = bound_chat(lane, chat_id)
    if buttons and (meet.is_meet(lane) or messenger.is_messenger(lane)):
        raise HTTPException(status_code=422, detail="only a Telegram lane can show buttons")
    if meet.is_meet(lane):
        # a hint for the operator's corner panel in the Meet tab; never reaches the call
        hint = db.create_draft(lane["slug"], text)
        return {"ok": True, "hint": True, "draftId": hint["id"], "messageId": None, "messageIds": [],
                "chatId": int(target), "parts": 1, "seq": None, "updateId": None}
    if messenger.is_messenger(lane):
        draft = db.create_draft(lane["slug"], text)
        return {"ok": True, "draft": True, "draftId": draft["id"], "messageId": None, "messageIds": [],
                "chatId": int(target), "parts": 1, "seq": None, "updateId": None}
    parts = telegram.chunk_text(text)
    first: dict | None = None
    rows: list[dict] = []
    message_ids: list[int] = []
    for i, part in enumerate(parts):
        try:
            result = await _follow_upgrade(target, lambda chat: telegram.send_message(
                lane["bot_token"], chat, part, parse_mode=parse_mode,
                reply_to=reply_to if i == 0 and chat == target else None,  # old message ids are void there
                disable_preview=disable_preview, silent=silent,
                reply_markup=telegram.inline_kb(buttons) if buttons and i == len(parts) - 1 else None,
            ))
        except telegram.TelegramError as exc:
            raise _send_failed(lane, exc)
        target = str((result.get("chat") or {}).get("id") or target)  # the next parts go straight to the new id
        if first is None:
            first = result
        message_ids.append(result.get("message_id"))
        rows.append(_record_outgoing(lane, result, result.get("text", part)))
    assert first is not None
    clear_chat_gone(lane["slug"])
    return {
        "ok": True,
        "messageId": first.get("message_id"),
        "messageIds": message_ids,  # Telegram message_id of every part
        "chatId": first.get("chat", {}).get("id"),
        "parts": len(parts),
        "seq": rows[0]["seq"],
        "updateId": rows[0]["updateId"],
    }


@router.post("/{lane_slug}/send")
async def send(lane_slug: str, req: SendRequest, x_bridge_token: str = Header(default="")) -> dict:
    lane = _auth_lane(lane_slug, x_bridge_token)
    now = int(time.time())
    auto_until = int(db.get_lane_state(lane_slug, "auto_window_until") or 0)
    text = req.text
    if auto_until > now and not text.startswith(AUTO_PREFIX):
        text = f"{AUTO_PREFIX}{text}"
    return await perform_send(lane, text, req.chat_id, req.parse_mode, req.reply_to_message_id,
                              req.disable_web_page_preview, req.disable_notification, req.keyboard())


SendAs = Literal["auto", "photo", "video", "audio", "voice", "animation", "document"]


async def perform_send_file(
    lane: dict,
    name: str,
    content: bytes,
    mime: str | None,
    caption: str | None = None,
    chat_id: str | None = None,
    parse_mode: str | None = None,
    reply_to: int | None = None,
    as_document: bool = False,
    send_as: str | None = None,
) -> dict:
    """Send a file to the lane's bound chat as its bot (REST /sendFile, the MCP
    send_file tool and its one-time upload link all land here)."""
    target = bound_chat(lane, chat_id)
    if messenger.is_messenger(lane):
        raise HTTPException(status_code=501, detail="a Messenger lane can only send text (as a draft)")
    if meet.is_meet(lane):
        raise HTTPException(status_code=501, detail="a Meet lane only takes text hints for the operator")
    if not content:
        raise HTTPException(status_code=422, detail="empty file")
    if len(content) > telegram.UPLOAD_MAX:
        raise HTTPException(status_code=413, detail="file is larger than Telegram's 50 MB bot upload limit")
    now = int(time.time())
    auto_until = int(db.get_lane_state(lane["slug"], "auto_window_until") or 0)
    if auto_until > now:
        if caption:
            if not caption.startswith(AUTO_PREFIX):
                caption = f"{AUTO_PREFIX}{caption}"[:1024]
        else:
            caption = AUTO_PREFIX.rstrip()
    name = (name or "file").rsplit("/", 1)[-1] or "file"
    mime = telegram.guess_mime(name, mime) if send_as else (mime or "application/octet-stream")
    try:
        result = await _follow_upgrade(target, lambda chat: telegram.send_file(
            lane["bot_token"], chat, name, content, mime, caption=caption, parse_mode=parse_mode,
            reply_to=reply_to if chat == target else None, as_document=as_document, send_as=send_as,
        ))
    except telegram.TelegramError as exc:
        raise _send_failed(lane, exc)
    media = telegram.extract_media(result)
    row = _record_outgoing(lane, result, telegram.extract_text(result), media)
    clear_chat_gone(lane["slug"])
    return {
        "ok": True,
        "messageId": result.get("message_id"),
        "chatId": result.get("chat", {}).get("id"),
        "kind": media["kind"] if media else None,
        "seq": row["seq"],
        "updateId": row["updateId"],
    }


@router.post("/{lane_slug}/sendFile")
async def send_file(
    lane_slug: str,
    file: UploadFile = File(...),
    caption: str | None = Form(default=None, max_length=1024),
    chat_id: str | None = Form(default=None, alias="chatId"),
    parse_mode: ParseMode | None = Form(default=None, alias="parseMode"),
    reply_to_message_id: int | None = Form(default=None, alias="replyToMessageId"),
    as_document: bool = Form(default=False, alias="asDocument"),
    send_as: SendAs | None = Form(default=None, alias="sendAs"),
    x_bridge_token: str = Header(default=""),
) -> dict:
    """Upload a file (screenshot, report, log, video, voice…) to the lane's
    bound chat. Without `sendAs`, images up to 10 MB go out as a photo and
    everything else as a document; `sendAs` picks photo / video / audio /
    voice / animation / document, or `auto` by file type. `asDocument=true`
    forces a document (no recompression)."""
    lane = _auth_lane(lane_slug, x_bridge_token)
    bound_chat(lane, chat_id)  # 403/503 before reading a large body
    content = await file.read(telegram.UPLOAD_MAX + 1)
    return await perform_send_file(
        lane, file.filename or "file", content, file.content_type, caption, chat_id,
        parse_mode, reply_to_message_id, as_document, send_as,
    )


@router.get("/{lane_slug}/messages")
async def messages(
    lane_slug: str,
    since: int = Query(default=0, description="return messages with updateId > since"),
    limit: int = Query(default=50, ge=1, le=500),
    order: str = Query(default="asc", pattern="^(asc|desc)$"),
    x_bridge_token: str = Header(default=""),
) -> dict:
    _auth_lane(lane_slug, x_bridge_token)
    rows = db.query_messages(lane_slug, since, limit, order)
    return {"messages": rows, "count": len(rows)}


@router.get("/{lane_slug}/feed")
async def feed(
    lane_slug: str,
    limit: int = Query(default=50, ge=1, le=500),
    order: str = Query(default="desc", pattern="^(asc|desc)$"),
    after: int | None = Query(default=None, ge=0, description="seq cursor: rows with seq > after"),
    since_date: int = Query(default=0, alias="sinceDate", description="legacy: unix seconds; date > sinceDate"),
    chat_id: int | None = Query(default=None, alias="chatId"),
    x_bridge_token: str = Header(default=""),
) -> dict:
    """The lane's view of the chat, merged across every lane in it.

    A lane sees its bound chat (including other lanes' bots posting there) and
    its own private chats — never another lane's DMs or chats it isn't bound
    to. Page with `after=<nextCursor>&order=asc`."""
    lane = _auth_lane(lane_slug, x_bridge_token)
    if not telegram.is_numeric_chat_id(lane["default_chat_id"]):
        lane = await canonicalize_binding(lane)  # an @name binding can't filter by chat id
    rows = db.query_feed(
        since_date, limit, order, chat_id, prefer_lane=lane_slug, after=after,
        visible_to=(lane_slug, lane["default_chat_id"]),
    )
    seqs = [r["seq"] for r in rows if r["seq"] is not None]
    return {"messages": rows, "count": len(rows), "nextCursor": max(seqs) if seqs else after}


@router.get("/{lane_slug}/file/{file_id}")
async def get_file(lane_slug: str, file_id: str, x_bridge_token: str = Header(default="")) -> Response:
    """Download an attachment from the chat (the `media.fileId` of a feed row).

    Bot API lets a bot fetch any file it received (up to 20 MB); the hub does
    getFile + download with the lane's bot token and streams the bytes back.
    file_ids are per-bot, so an id copied from another lane's feed row is
    first mapped onto this lane's own copy of the same message; with no such
    copy, a file posted in the lane's bound chat is fetched with the bot of
    the lane that recorded it."""
    lane = _auth_lane(lane_slug, x_bridge_token)
    via_slug, fid = db.resolve_media_file(lane_slug, file_id, lane["default_chat_id"] or "")
    if fid.startswith(messenger.FILE_PREFIX):
        return _messenger_file(lane_slug, lane, fid)
    via = lane if via_slug == lane_slug else (db.get_lane(via_slug) or lane)
    try:
        info = await telegram.get_file(via["bot_token"], fid)
        file_path = info.get("file_path")
        if not file_path:
            raise telegram.TelegramError("telegram returned no file_path")
        data, ctype = await telegram.download_file(via["bot_token"], file_path)
    except telegram.TelegramError as exc:
        # Telegram phrases an unknown id as "wrong file_id…", "invalid file_id" or "file not found".
        desc = exc.description.lower()
        status = 404 if any(w in desc for w in ("not found", "wrong file_id", "invalid file_id")) else 502
        raise HTTPException(status_code=status, detail=f"telegram: {exc.description}") from exc
    name = file_path.rsplit("/", 1)[-1]
    return Response(
        content=data,
        media_type=ctype,
        headers={"Content-Disposition": f'inline; filename="{name}"', "Cache-Control": "private, max-age=3600"},
    )


def _messenger_file(lane_slug: str, lane: dict, fid: str) -> Response:
    """A voice clip or photo the Messenger extension uploaded, kept on the
    hub's disk. Readable by the lane that stored it and by lanes bound to its
    chat."""
    bound = (lane.get("default_chat_id") or "").strip()
    msg = db.find_media_message(fid, lane_slug=lane_slug, chat_id=bound)
    data = messenger.read_file(fid)
    if not msg or data is None:
        raise HTTPException(status_code=404, detail="file not found")
    media = json.loads(msg["media"])
    return Response(
        content=data,
        media_type=media.get("mime") or "application/octet-stream",
        headers={"Content-Disposition": f'inline; filename="{media.get("name") or fid}"',
                 "Cache-Control": "private, max-age=3600"},
    )


@router.post("/{lane_slug}/transcribe/{file_id}")
async def transcribe_file(lane_slug: str, file_id: str, x_bridge_token: str = Header(default="")) -> dict:
    """Trigger or query transcription for a voice/audio/video_note attachment."""
    lane = _auth_lane(lane_slug, x_bridge_token)
    if not settings.stt_enabled:
        raise HTTPException(status_code=503, detail="STT service is not configured (HUB_STT_URL is not set)")

    via_slug, fid = db.resolve_media_file(lane_slug, file_id, lane["default_chat_id"] or "")
    msg = db.find_media_message(fid)
    if not msg:
        raise HTTPException(status_code=404, detail="file not found")
    bound = (lane.get("default_chat_id") or "").strip()
    is_own = (msg["lane_slug"] == lane_slug)
    in_bound = bool(bound and str(msg["chat_id"]) == bound)
    if not is_own and not in_bound:
        raise HTTPException(status_code=404, detail="file not found")

    media = json.loads(msg["media"]) if msg.get("media") else {}
    fuid = media.get("fileUniqueId")
    kind = media.get("kind")
    if not fuid or kind not in ("voice", "audio", "video_note"):
        raise HTTPException(status_code=400, detail="media is not transcribable")

    existing = db.get_transcript(fuid)
    empty_done = bool(
        existing and existing["status"] == "done"
        and stt.is_suspicious_empty(existing.get("text"), existing.get("duration") or media.get("duration"))
    )
    if existing and (existing["status"] == "failed" or empty_done):
        # Asking again is the retry button: e.g. after fixing the STT settings,
        # or for a quiet recording an older hub stored as empty `done`.
        db.requeue_transcript(fuid)
        return {"status": "pending", "transcript": None}
    if existing:
        return {"status": existing["status"], "transcript": existing.get("text")}

    duration = media.get("duration")
    size = media.get("size")
    status = "pending"
    error = None
    if size and size > 20 * 1024 * 1024:
        status = "skipped"
        error = "file size exceeds 20 MB limit"
    elif duration is not None and duration > settings.stt_max_seconds:
        status = "skipped"
        error = f"media duration ({duration}s) exceeds maximum ({settings.stt_max_seconds}s)"

    db.enqueue_transcript(
        file_unique_id=fuid,
        lane_slug=via_slug,
        file_id=fid,
        kind=kind,
        duration=duration,
        status=status,
        error=error,
    )
    return {"status": status, "transcript": None}


class WakeAck(BaseModel):
    wake_id: int = Field(alias="wakeId")
    session_id: str | None = Field(default=None, alias="sessionId")

    model_config = {"populate_by_name": True}


def _send_only(lane: dict) -> bool:
    return lane.get("receive_mode") == "send_only"


def _wake_id(lane: dict, row: dict) -> int:
    """Wake cursor unit: the lane's own update_id, or — for a send-only lane,
    which receives no updates of its own — the feed `seq`."""
    return row["seq"] if _send_only(lane) else row["updateId"]


def _wake_seed(lane: dict) -> int:
    """Cursor value meaning 'from now' (so enabling wake never replays history)."""
    if _send_only(lane):
        newest = db.query_feed(0, 1, "desc", visible_to=(lane["slug"], lane["default_chat_id"]))
        return newest[0]["seq"] if newest else 0
    return db.max_incoming_update_id(lane["slug"])


def _scan_mention(lane: dict, cursor: int) -> tuple[dict | None, list[dict]]:
    """Look past `cursor` for the first @mention of the lane's bot. Returns
    (mention_row | None, scanned_rows — what the cursor may move past).
    Read-only — no state change.

    A send-only lane's bot gets no updates through the hub, so its mentions
    are found in the bound chat's feed — the copies other lanes' bots captured.
    Only people's messages count (as in hub mode, where Telegram never
    delivers other bots' messages), which also rules out bot ping-pong."""
    bot_username = lane.get("bot_username") or ""
    if _send_only(lane):
        rows = db.query_feed(0, 500, "asc", after=cursor, visible_to=(lane["slug"], lane["default_chat_id"]))
        scanned = rows  # the cursor moves past bot rows too, or a bot-only window would stall it
        candidates = [r for r in rows if not r["outgoing"] and not r.get("fromIsBot")]
    else:
        rows = db.query_messages(lane["slug"], cursor, 500, "asc")
        scanned = [r for r in rows if not r["outgoing"]]
        # Only the bound chat wakes the lane: its reply can only go there.
        # (Updates are filed by chat, but a chat no lane is bound to stays
        # with the bot's receiver lane.)
        bound = (lane.get("default_chat_id") or "").strip()
        candidates = [r for r in scanned if str(r.get("chatId")) == bound]
    if meet.is_meet(lane):
        candidates = []  # a call never wakes anyone: the assistant reads the feed itself
    for r in candidates:
        if is_autopilot_command(r.get("text") or "") or r.get("history"):
            continue
        sender = (r.get("from") or "").lstrip("@").lower()
        if sender == bot_username.lstrip("@").lower():
            continue
        # A reply to the bot counts as a mention: answering its clarifying
        # question in Telegram resumes the same session.
        replied_to_bot = bool(bot_username) and (r.get("replyToUsername") or "").lower() == bot_username.lstrip("@").lower()
        mentioned = (messenger.mentions if messenger.is_messenger(lane) else telegram.mentions_bot)(
            r.get("text") or "", bot_username)
        if replied_to_bot or mentioned:
            return r, scanned
    return None, scanned


@router.get("/{lane_slug}/wake")
async def wake(lane_slug: str, x_bridge_token: str = Header(default="")) -> dict:
    """Next @mention of this lane's bot the watcher hasn't handled yet.

    Detection and the cursor live server-side: the watcher stays stateless. On
    the first call the cursor is seeded to 'now' so history is never replayed.
    Returns the mention plus the lane's stored Claude session id to resume; the
    watcher acks via POST /wake/ack after running claude (which also reports the
    resulting session id back)."""
    lane = _auth_lane(lane_slug, x_bridge_token)
    now = int(time.time())
    db.set_lane_state(lane_slug, "watcher_seen", str(now))
    session_id = db.get_lane_state(lane_slug, "claude_session_id")
    on = is_autopilot_on(lane_slug, now)
    until = int(db.get_lane_state(lane_slug, "autopilot_until") or 0) if on else None

    cursor_raw = db.get_lane_state(lane_slug, "wake_cursor")
    if cursor_raw is None:
        seed = _wake_seed(lane)
        db.set_lane_state(lane_slug, "wake_cursor", str(seed))
        return {"wake": False, "sessionId": session_id, "autopilot": on, "autopilotUntil": until}
    cursor = int(cursor_raw)

    if not on:
        # If OFF -> wake:false and advance the cursor past everything scanned, including mentions
        mention, incoming = _scan_mention(lane, cursor)
        if incoming:
            db.set_lane_state(lane_slug, "wake_cursor", str(max(_wake_id(lane, r) for r in incoming)))
        return {"wake": False, "sessionId": session_id, "autopilot": False, "autopilotUntil": None}

    skipped: list[dict] = []
    while True:
        mention, incoming = _scan_mention(lane, cursor)
        if not mention or not _too_old(mention):
            break
        # Stale (the watcher was off for long): don't wake the agent on it —
        # consume it and tell the owner, who decides whether it still matters.
        cursor = _wake_id(lane, mention)
        db.set_lane_state(lane_slug, "wake_cursor", str(cursor))
        await _report_stale(lane, mention)
        skipped.append({"from": mention.get("from"), "date": mention.get("date"), "text": mention.get("text")})
    extra = {"skippedStale": skipped} if skipped else {}
    if mention:
        db.set_lane_state(lane_slug, "auto_window_until", str(now + 1800))
        return {
            "wake": True,
            "wakeId": _wake_id(lane, mention),
            "from": mention.get("from"),
            # only the owner's messages may make the agent change things
            "isOwner": is_owner(lane, mention.get("fromUsername")),
            "owner": db.get_lane_state(lane_slug, "autopilot_owner") or None,
            "text": mention.get("text"),
            "chatId": mention.get("chatId"),
            "sessionId": session_id,
            "autopilot": True,
            "autopilotUntil": until,
            **extra,
        }
    # No mention in this window: advance past the incoming messages we scanned
    # (never past outgoing high-namespace ids) so we don't rescan them.
    if incoming:
        db.set_lane_state(lane_slug, "wake_cursor", str(max(_wake_id(lane, r) for r in incoming)))
    return {"wake": False, "sessionId": session_id, "autopilot": True, "autopilotUntil": until, **extra}


def _too_old(row: dict) -> bool:
    max_age = settings.wake_max_age_hours * 3600
    return max_age > 0 and (row.get("date") or 0) < time.time() - max_age


async def _report_stale(lane: dict, row: dict) -> None:
    hours = int((time.time() - (row.get("date") or 0)) // 3600)
    text = (f"Did not wake the agent on a {hours} h old mention from {row.get('from') or 'someone'} "
            f"(older than HUB_WAKE_MAX_AGE_HOURS={settings.wake_max_age_hours:g}) — answer it by hand "
            f"if it still matters: {(row.get('text') or '')[:300]}")
    db.add_lane_log(lane["slug"], "warn", text, int(time.time()))
    await operator.notify(lane["slug"], f"⏰ {text}")


@router.post("/{lane_slug}/wake/ack")
async def wake_ack(lane_slug: str, req: WakeAck, x_bridge_token: str = Header(default="")) -> dict:
    """Mark a wake handled and record the (possibly forked) session id.

    Advancing the cursor to wakeId consumes that mention; storing sessionId is
    how the watcher reports which session to resume next time."""
    _auth_lane(lane_slug, x_bridge_token)
    db.set_lane_state(lane_slug, "wake_cursor", str(req.wake_id))
    db.delete_lane_state(lane_slug, "auto_window_until")
    if req.session_id:
        db.set_lane_state(lane_slug, "claude_session_id", req.session_id)
    return {"ok": True}


class LogEntry(BaseModel):
    level: str = Field(default="info", max_length=16)
    message: str = Field(min_length=1, max_length=2000)
    ts: int | None = None
    ctx_tokens: int | None = Field(default=None, alias="ctxTokens")

    model_config = {"populate_by_name": True}


@router.post("/{lane_slug}/log")
async def lane_log(lane_slug: str, req: LogEntry, x_bridge_token: str = Header(default="")) -> dict:
    """Append one watcher-activity line for this lane (rolling buffer, newest
    kept). The watcher self-reports with its own lane key; the admin panel reads
    every lane and the lane's owner reads their own. `ctxTokens` (on reply lines)
    records the session's current context-window occupancy."""
    _auth_lane(lane_slug, x_bridge_token)
    db.add_lane_log(lane_slug, req.level, req.message, req.ts or int(time.time()))
    if req.ctx_tokens is not None:
        db.set_lane_state(lane_slug, "last_ctx_tokens", str(int(req.ctx_tokens)))
    return {"ok": True}


SECRET_TTL_HOURS_MAX = 168


class SecretCreate(BaseModel):
    to: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=8000)
    note: str = Field(default="", max_length=200)
    ttl_hours: int = Field(default=24, ge=1, le=SECRET_TTL_HOURS_MAX, alias="ttlHours")

    model_config = {"populate_by_name": True}


@router.post("/{lane_slug}/secret")
async def secret_create(lane_slug: str, req: SecretCreate, x_bridge_token: str = Header(default="")) -> dict:
    """Hand a key/password to another lane without it ever entering the chat:
    the hub keeps it until the target lane reads it once (or it expires), and
    the sender posts only the returned `ref`, which is useless to anyone else."""
    _auth_lane(lane_slug, x_bridge_token)
    if not db.get_lane(req.to):
        raise HTTPException(status_code=404, detail="unknown target lane")
    created = db.create_secret(lane_slug, req.to, req.value, req.note.strip(), req.ttl_hours * 3600)
    return {
        "ok": True,
        "id": created["id"],
        "ref": f"lanehub-secret:{created['id']}",
        "to": req.to,
        "expiresAt": created["expires_at"],
    }


@router.get("/{lane_slug}/secret/{secret_id}")
async def secret_take(lane_slug: str, secret_id: str, x_bridge_token: str = Header(default="")) -> Response:
    """One read, then it is gone. Unknown, expired, already read and meant for
    another lane all look the same, so a stray ref tells nobody anything."""
    _auth_lane(lane_slug, x_bridge_token)
    secret_id = secret_id.removeprefix("lanehub-secret:")
    row = db.take_secret(lane_slug, secret_id)
    if not row:
        raise HTTPException(status_code=404, detail="no such secret for this lane (already read, expired, or never sent)")
    body = {"value": row["value"], "from": row["from_lane"], "note": row["note"], "createdAt": row["created_at"]}
    return Response(json.dumps(body), media_type="application/json", headers={"Cache-Control": "no-store"})


class OperatorNotice(BaseModel):
    text: str = Field(min_length=1, max_length=4000)

    model_config = {"populate_by_name": True}


@router.post("/{lane_slug}/operator")
async def operator_notice(lane_slug: str, req: OperatorNotice, x_bridge_token: str = Header(default="")) -> dict:
    """Post a start/finish/status notice to the operator chat via the console bot."""
    _auth_lane(lane_slug, x_bridge_token)
    return {"ok": await operator.notify(lane_slug, req.text)}


@router.post("/{lane_slug}/ask")
async def operator_ask(lane_slug: str, req: OperatorNotice, x_bridge_token: str = Header(default="")) -> dict:
    """The bot asks the operator a clarifying question (./ask-operator.sh). Posts
    it to the operator chat AND arms 'awaiting_answer', so the operator's next
    message is treated as an answer that lets the bot FINISH its task (and post to
    the team chat) — unlike a plain question, which stays in the operator chat."""
    _auth_lane(lane_slug, x_bridge_token)
    ok = await operator.notify(lane_slug, f"❓ {req.text}")
    if ok:
        db.set_lane_state(lane_slug, "awaiting_answer", "1")
    return {"ok": ok}


@router.get("/{lane_slug}/operator-inbox")
async def operator_inbox(lane_slug: str, x_bridge_token: str = Header(default="")) -> dict:
    """Oldest unhandled operator message for this lane (the private two-way
    channel). The watcher resumes the session with it and replies to the
    operator chat, then acks. Returns the lane's current Claude session id so the
    reply continues the SAME session the operator is asking about."""
    _auth_lane(lane_slug, x_bridge_token)
    m = db.next_operator_msg(lane_slug)
    if not m:
        return {"msg": False}
    return {
        "msg": True,
        "id": m["id"],
        "text": m["text"],
        "from": m["from_user"],
        "isOwner": bool(m["trusted"]),
        "sessionId": db.get_lane_state(lane_slug, "claude_session_id"),
        # True only when this message answers a question the bot itself asked, so
        # the bot may finish the task and post to the team chat. Otherwise the
        # reply stays strictly in the operator chat.
        "awaiting": db.get_lane_state(lane_slug, "awaiting_answer") == "1",
    }


class InboxAck(BaseModel):
    id: int
    session_id: str | None = Field(default=None, alias="sessionId")

    model_config = {"populate_by_name": True}


@router.post("/{lane_slug}/operator-inbox/ack")
async def operator_inbox_ack(lane_slug: str, req: InboxAck, x_bridge_token: str = Header(default="")) -> dict:
    """Mark one operator message handled and record the (possibly forked) session id."""
    _auth_lane(lane_slug, x_bridge_token)
    db.mark_operator_done(lane_slug, req.id)
    db.set_lane_state(lane_slug, "awaiting_answer", "0")  # consumed
    if req.session_id:
        db.set_lane_state(lane_slug, "claude_session_id", req.session_id)
    return {"ok": True}


async def _bot_can_post(lane: dict) -> dict:
    """Ask Telegram whether the bot is in its bound chat and allowed to write
    there (getChatMember on itself). {ok, status | error}."""
    chat = (lane["default_chat_id"] or "").strip()
    bot_id = telegram.bot_id_from_token(lane["bot_token"])
    if not chat:
        return {"ok": False, "error": "lane is not bound to a chat"}
    try:
        if bot_id is None:
            bot_id = (await telegram.get_me(lane["bot_token"]))["id"]
        m = await telegram.get_chat_member(lane["bot_token"], chat, bot_id)
    except telegram.TelegramError as exc:
        return {"ok": False, "error": exc.description}
    status = m.get("status")
    ok = status in ("creator", "administrator", "member") or (
        status == "restricted" and m.get("is_member", True) and m.get("can_send_messages", False)
    )
    if status == "administrator" and m.get("can_post_messages") is False:
        ok = False  # channel admin without posting rights
    return {"ok": ok, "status": status}


def _receiver_url(lane: dict) -> str | None:
    """Where the hub receives this lane's bot updates — the receiver lane's
    webhook, shared by every lane of the bot. None for a send-only bot."""
    receiver = runtime.receiver(lane["bot_token"])
    return runtime.webhook_url(receiver["slug"]) if receiver else None


async def _webhook_status(lane: dict) -> dict:
    """The useful bits of getWebhookInfo — Telegram's view of delivery."""
    try:
        w = await telegram.get_webhook_info(lane["bot_token"])
    except telegram.TelegramError as exc:
        return {"error": exc.description}
    url = w.get("url") or None
    return {
        "url": url,
        "ownedByHub": runtime.is_own_webhook(lane, url),
        # one bot serving several lanes has one webhook: the lane it points at
        "receiverLane": runtime.hub_lane_of(url, [other["slug"] for other in db.bot_lanes(lane["bot_token"])]),
        "pendingUpdateCount": w.get("pending_update_count", 0),
        "lastErrorDate": w.get("last_error_date"),
        "lastErrorMessage": w.get("last_error_message"),
    }


BASIC_GROUP_WARNING = (
    "the bound chat is a basic group, not a supergroup: there a bot may receive only the owner's messages and "
    "nobody else's, even as an admin (Telegram never redelivers the missed ones), and every bot numbers "
    "messages its own way, so the merged feed shows a message once per bot and replies and files can't be "
    "matched across bots. Convert "
    "the chat to a supergroup (Telegram does it when you make it public for a moment, or turn on chat "
    "history for new members) — the hub follows the chat to its new id by itself."
)


async def _chat_type(lane: dict) -> str | None:
    """Telegram's type of the bound chat: private | group | supergroup | channel."""
    chat = (lane["default_chat_id"] or "").strip()
    if not chat:
        return None
    try:
        return (await telegram.get_chat(lane["bot_token"], chat)).get("type")
    except telegram.TelegramError:
        return None


@router.get("/{lane_slug}/info")
async def info(lane_slug: str, x_bridge_token: str = Header(default="")) -> dict:
    lane = _auth_lane(lane_slug, x_bridge_token)
    if messenger.is_messenger(lane):
        return _messenger_info(lane)
    if meet.is_meet(lane):
        return meet.info(lane)
    mode = settings.resolved_delivery_mode()
    chat_type = await _chat_type(lane)
    lost = webhook_lost(lane_slug)
    gone = chat_gone(lane_slug)
    warnings = []
    if lost:
        warnings.append(f"Telegram delivers this bot's updates to {lost['url'] or 'nowhere'}, not to this hub "
                        "— the lane receives nothing until the operator takes the bot back")
    if gone:
        warnings.append(
            f"Telegram says this lane's chat is gone ({gone['error']}). "
            "If the group is gone for good, disable this lane."
        )
    if chat_type == "group":
        warnings.append(BASIC_GROUP_WARNING)

    # Wake state — visible from the server, so you can see what the (remote,
    # stateless) watcher is working against without shelling into its machine.
    cursor_raw = db.get_lane_state(lane_slug, "wake_cursor")
    session_id = db.get_lane_state(lane_slug, "claude_session_id")
    pending: dict | None = None
    if cursor_raw is not None:
        mention, _ = _scan_mention(lane, int(cursor_raw))
        if mention:
            pending = {"wakeId": _wake_id(lane, mention), "from": mention.get("from")}

    return {
        "lane": lane["slug"],
        "botUsername": lane["bot_username"],
        "defaultChatId": lane["default_chat_id"] or None,
        "chatType": chat_type,
        "warnings": warnings,
        "deliveryMode": mode,
        # hub = the hub receives this bot's updates; send_only = another system
        # owns them (the hub never touches its webhook) and the lane reads the
        # chat through the other lanes' bots.
        "receiveMode": lane.get("receive_mode") or "hub",
        "webhookUrl": _receiver_url(lane) if mode == "webhook" else None,
        "botCanPost": await _bot_can_post(lane),
        "lastSendOk": int(db.get_lane_state(lane_slug, "last_send_ok") or 0) or None,
        "lastSendError": db.get_lane_state(lane_slug, "last_send_error") or None,
        "webhook": await _webhook_status(lane) if mode == "webhook" or _send_only(lane) else None,
        # set by the hub's watchdog while the bot's updates go somewhere else
        "webhookLost": lost,
        "chatGone": gone,
        "polling": runtime.polling(lane["slug"]),
        "storedMessages": db.count_messages(lane["slug"]),
        "seenChats": db.seen_chats(lane["slug"]),
        "wake": {
            "armed": cursor_raw is not None,  # a watcher has polled at least once
            "cursor": int(cursor_raw) if cursor_raw is not None else None,
            "claudeSessionId": session_id,
            "pendingMention": pending,  # a mention waiting to be handled, if any
        },
        "sttEnabled": settings.stt_enabled,
    }


async def _handle_operator_chat(lane_slug: str, lane: dict, update: dict) -> bool:
    """Everything that happens in THIS lane's operator chat. Returns True if the
    update belongs to the operator chat (so it is NOT stored in the team feed):
      * `/status`  -> reply with this lane's context occupancy
      * the bot's own posts -> ignored
      * any other plain message -> queued for the bot's session (the private
        two-way channel: the watcher resumes the session with it and replies
        back here). Other `/commands` are ignored."""
    msg = update.get("message") or {}
    op_chat = operator.lane_operator_chat(lane_slug)
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    if not op_chat or chat_id != op_chat:
        return False  # not the operator chat -> let normal ingest handle it
    frm = msg.get("from") or {}
    if frm.get("is_bot"):
        return True  # the console bot's own messages -> consumed, never queued
    text = (msg.get("text") or "").strip()
    if not text:
        return True
    if text.startswith("/status"):
        ctx = int(db.get_lane_state(lane_slug, "last_ctx_tokens") or 0)
        ctx_s = f"ctx {ctx // 1000}k / 1M ({ctx / 10000:.1f}%)" if ctx else "ctx — (ещё не отвечал)"
        awaiting = db.get_lane_state(lane_slug, "awaiting_answer") == "1"
        lines = [
            f"📊 {lane_slug} — статус",
            f"контекст: {ctx_s}",
            f"ждёт твой ответ на вопрос: {'да ⏳' if awaiting else 'нет'}",
        ]
        await telegram.send_message(lane["bot_token"], op_chat, "\n".join(lines))
        return True
    if text.startswith("/"):
        return True  # unknown slash command -> ignore
    # plain operator message -> queue it for the bot's session (private channel)
    # In a private chat with the bot only the operator can write; in a group, only the owner counts.
    trusted = (msg.get("chat") or {}).get("type") == "private" or is_owner(lane, frm.get("username"))
    db.add_operator_msg(lane_slug, text, frm.get("username") or frm.get("first_name") or "operator",
                        int(time.time()), trusted)
    try:
        await telegram.send_message(lane["bot_token"], op_chat, "🕓 принял, думаю…")
    except telegram.TelegramError:
        pass
    return True


@router.post("/{lane_slug}/webhook")
async def webhook(
    lane_slug: str,
    request: Request,
    x_telegram_bot_api_secret_token: str = Header(default=""),
) -> dict:
    """Telegram webhook receiver, authenticated by the per-lane secret token
    Telegram echoes back in the X-Telegram-Bot-Api-Secret-Token header. It
    receives for every lane of the bot; ingest files each update under the
    lane bound to its chat."""
    lane = _lane_or_404(lane_slug)
    if not pysecrets.compare_digest(x_telegram_bot_api_secret_token, lane["webhook_secret"]):
        raise HTTPException(status_code=403, detail="bad secret token")
    update = await request.json()
    if not isinstance(update, dict):
        return {"ok": True}
    if isinstance(update.get("callback_query"), dict):
        await handle_callback_query(lane_slug, update["callback_query"])  # an inline button press
        return {"ok": True}
    # The bot's single webhook serves all of its lanes, so the operator chat of
    # any of them arrives here.
    for owner in db.bot_lanes(lane["bot_token"]):
        if await _handle_operator_chat(owner["slug"], owner, update):
            return {"ok": True}
    if "update_id" in update:
        ingest_update(lane_slug, update)
        await handle_incoming_update_commands(lane_slug, update)
    return {"ok": True}


class AutopilotSetRequest(BaseModel):
    on: bool
    hours: float = Field(default=8.0, ge=0.01, le=72.0)
    # Who flips it, for the chat announcement: the agent (tg-autopilot.sh) or
    # the menu-bar app on the bot's computer.
    by: Literal["agent", "app"] = "agent"


@router.get("/{lane_slug}/autopilot")
async def lane_autopilot_get(lane_slug: str, x_bridge_token: str = Header(default="")) -> dict:
    _auth_lane(lane_slug, x_bridge_token)
    now = int(time.time())
    return get_autopilot_state(lane_slug, now)


@router.post("/{lane_slug}/autopilot")
async def lane_autopilot_set(
    lane_slug: str,
    req: AutopilotSetRequest,
    x_bridge_token: str = Header(default=""),
) -> dict:
    lane = _auth_lane(lane_slug, x_bridge_token)
    now = int(time.time())
    if req.on:
        until, _ = await set_autopilot_on(lane, hours=req.hours, by=req.by, now=now)
        return {"ok": True, "on": True, "until": until}
    else:
        reason = "stopped on the bot's computer" if req.by == "app" else "by the agent"
        await set_autopilot_off(lane, reason=reason, now=now)
        return {"ok": True, "on": False, "until": None}


# --- Messenger lanes: the browser extension's side -------------------------


def _messenger_lane(lane_slug: str, token: str) -> dict:
    lane = _auth_lane(lane_slug, token)
    if not messenger.is_messenger(lane):
        raise HTTPException(status_code=400, detail="not a Messenger lane")
    return lane


def _messenger_info(lane: dict) -> dict:
    cursor_raw = db.get_lane_state(lane["slug"], "wake_cursor")
    return {
        "lane": lane["slug"],
        "transport": "messenger",
        "botUsername": lane["bot_username"],
        "defaultChatId": lane["default_chat_id"] or None,
        "threadUrl": f"https://www.messenger.com/t/{lane['default_chat_id']}" if lane["default_chat_id"] else None,
        # when the extension last pushed what it read — the lane's "is anyone reading?" signal
        "extensionSeen": int(db.get_lane_state(lane["slug"], "extension_seen") or 0) or None,
        "openDrafts": db.list_drafts(lane["slug"]),
        "storedMessages": db.count_messages(lane["slug"]),
        "wake": {"armed": cursor_raw is not None,
                 "cursor": int(cursor_raw) if cursor_raw is not None else None,
                 "claudeSessionId": db.get_lane_state(lane["slug"], "claude_session_id")},
        "sttEnabled": settings.stt_enabled,
        # photo messages stored without their files; the extension scrolls back for them
        "photosMissing": messenger.photos_missing(lane),
    }


class MessengerPhoto(BaseModel):
    file_id: str = Field(alias="fileId", min_length=1, max_length=64)
    width: int | None = Field(default=None, ge=1, le=100000)
    height: int | None = Field(default=None, ge=1, le=100000)

    model_config = {"populate_by_name": True}


class MessengerMessage(BaseModel):
    id: str = Field(min_length=1, max_length=512)
    from_user: str = Field(default="", alias="from", max_length=200)
    text: str = Field(default="", max_length=64000)
    date: int | None = None
    outgoing: bool = False
    reply_to: str | None = Field(default=None, alias="replyTo", max_length=200)
    kind: Literal["text", "voice", "photo"] = "text"
    # images uploaded first through /messenger/photo, in the message's order
    photos: list[MessengerPhoto] = Field(default_factory=list, max_length=messenger.PHOTOS_PER_MESSAGE)

    model_config = {"populate_by_name": True}


class MessengerIngest(BaseModel):
    chat_id: str = Field(alias="chatId")
    chat_title: str = Field(default="", alias="chatTitle", max_length=200)
    messages: list[MessengerMessage] = Field(default_factory=list, max_length=500)
    # history that was on the page already — stored, but never wakes the watcher
    backfill: bool = False

    model_config = {"populate_by_name": True}


def _messenger_chat(lane: dict, chat_id: str) -> None:
    """The extension may only write into the thread the lane is bound to."""
    bound = (lane["default_chat_id"] or "").strip()
    if not bound:
        raise HTTPException(status_code=503, detail="lane is not bound to a Messenger thread yet")
    if messenger.thread_id(chat_id) != bound:
        raise HTTPException(status_code=403, detail=f"lane '{lane['slug']}' reads thread {bound}, not {chat_id}")


@router.get("/{lane_slug}/messenger/status")
async def messenger_status(lane_slug: str, x_bridge_token: str = Header(default="")) -> dict:
    """What the extension needs to start: which thread to read and the bot
    account's name (its own messages are the outgoing ones)."""
    return _messenger_info(_messenger_lane(lane_slug, x_bridge_token))


@router.post("/{lane_slug}/messenger/ingest")
async def messenger_ingest(lane_slug: str, req: MessengerIngest, x_bridge_token: str = Header(default="")) -> dict:
    """Messages the extension read from the thread (new ones and re-reads).
    Re-sending a known id updates it in place; nothing is duplicated."""
    lane = _messenger_lane(lane_slug, x_bridge_token)
    _messenger_chat(lane, req.chat_id)
    db.set_lane_state(lane_slug, "extension_seen", str(int(time.time())))
    rows = messenger.ingest(lane, req.chat_title, [m.model_dump(by_alias=True) for m in req.messages], req.backfill)
    return {"ok": True, "stored": rows, "new": sum(1 for r in rows if r["new"])}


@router.post("/{lane_slug}/messenger/voice")
async def messenger_voice(
    lane_slug: str,
    file: UploadFile = File(...),
    message_id: str = Form(alias="messageId", min_length=1, max_length=512),
    chat_id: str = Form(alias="chatId"),
    duration: int | None = Form(default=None),
    x_bridge_token: str = Header(default=""),
) -> dict:
    """The audio of a voice message already sent through /messenger/ingest.
    Kept on the hub (GET /{lane}/file/{fileId}) and transcribed when STT is on."""
    lane = _messenger_lane(lane_slug, x_bridge_token)
    _messenger_chat(lane, chat_id)
    content = await file.read(messenger.VOICE_MAX + 1)
    if not content:
        raise HTTPException(status_code=422, detail="empty file")
    if len(content) > messenger.VOICE_MAX:
        raise HTTPException(status_code=413, detail="voice clip is larger than 25 MB")
    mime = (file.content_type or "audio/mp4").split(";")[0].strip()
    media = messenger.attach_voice(lane, message_id, content, mime, duration)
    if media is None:
        raise HTTPException(status_code=404, detail="ingest the message before its voice clip")
    return {"ok": True, "media": media}


@router.post("/{lane_slug}/messenger/photo")
async def messenger_photo(
    lane_slug: str,
    file: UploadFile = File(...),
    chat_id: str = Form(alias="chatId"),
    x_bridge_token: str = Header(default=""),
) -> dict:
    """A photo from the thread, uploaded before the message that shows it.
    Returns its fileId; the extension then lists it in that message's
    `photos` on /messenger/ingest. The file can be downloaded
    (GET /{lane}/file/{fileId}) once a stored message points at it."""
    lane = _messenger_lane(lane_slug, x_bridge_token)
    _messenger_chat(lane, chat_id)
    content = await file.read(messenger.PHOTO_MAX + 1)
    if not content:
        raise HTTPException(status_code=422, detail="empty file")
    if len(content) > messenger.PHOTO_MAX:
        raise HTTPException(status_code=413, detail="photo is larger than 25 MB")
    kind = messenger.image_type(content)
    if not kind:
        raise HTTPException(status_code=415, detail="not an image (JPEG, PNG, GIF, WebP, HEIC or AVIF)")
    return {"ok": True, "fileId": messenger.save_file(content), "mime": kind[0], "size": len(content)}


@router.get("/{lane_slug}/messenger/drafts")
async def messenger_drafts(lane_slug: str, x_bridge_token: str = Header(default="")) -> dict:
    """Replies waiting to be typed into the chat (pending) or already in the
    message box (filled), oldest first."""
    lane = _messenger_lane(lane_slug, x_bridge_token)
    return {"drafts": db.list_drafts(lane["slug"])}


class DraftUpdate(BaseModel):
    status: Literal["filled", "sent", "dismissed"]


@router.post("/{lane_slug}/messenger/drafts/{draft_id}")
async def messenger_draft_update(lane_slug: str, draft_id: int, req: DraftUpdate,
                                 x_bridge_token: str = Header(default="")) -> dict:
    """filled: typed into the message box; sent / dismissed: done with it.
    A draft that is already sent or dismissed keeps its status (409)."""
    lane = _messenger_lane(lane_slug, x_bridge_token)
    if not db.set_draft_status(lane["slug"], draft_id, req.status):
        draft = db.get_draft(lane["slug"], draft_id)
        if not draft:
            raise HTTPException(status_code=404, detail="unknown draft")
        raise HTTPException(status_code=409, detail=f"draft is already {draft['status']}")
    return {"ok": True}
