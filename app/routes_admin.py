"""Operator API for the web UI (single-operator hub).

Login/logout live in routes_auth (POST /api/login sets the shared `hub_session`
cookie — an HMAC over an expiry + subject, secret persisted in the DB). This
module owns the token machinery (sign_token/token_subject/require_admin) plus
every /admin/api/* endpoint, all of which require an admin-subject cookie.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets as pysecrets
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, Cookie, HTTPException
from typing import Literal

from pydantic import BaseModel, Field

from . import db, meet, messenger, telegram
from .autopilot import get_autopilot_state, set_autopilot_off
from .config import settings
from .routes_bridge import _receiver_url, perform_send
from .runtime import chat_gone, clear_chat_gone, runtime, webhook_lost

router = APIRouter(prefix="/admin/api")

SESSION_COOKIE = "hub_session"
SESSION_TTL = 7 * 24 * 3600
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def sign_token(subject: str, expiry: int) -> str:
    """Signed session token carrying the operator subject ('admin')."""
    mac = hmac.new(db.session_secret().encode(), f"{expiry}:{subject}".encode(), hashlib.sha256)
    return f"{expiry}.{mac.hexdigest()}.{subject}"


def token_subject(token: str | None) -> str | None:
    if not token:
        return None
    parts = token.split(".", 2)
    if len(parts) != 3:
        return None
    expiry_raw, mac, subject = parts
    try:
        expiry = int(expiry_raw)
    except ValueError:
        return None
    if expiry <= time.time():
        return None
    expected = hmac.new(
        db.session_secret().encode(), f"{expiry}:{subject}".encode(), hashlib.sha256
    ).hexdigest()
    return subject if pysecrets.compare_digest(mac, expected) else None


def _check_session(token: str | None) -> bool:
    return token_subject(token) == "admin"


def require_admin(hub_session: str | None = Cookie(default=None)) -> None:
    if not _check_session(hub_session):
        raise HTTPException(status_code=401, detail="admin login required")


def _lane_view(lane: dict) -> dict:
    mode = settings.resolved_delivery_mode()
    siblings = db.bot_lanes(lane["bot_token"])
    return {
        "slug": lane["slug"],
        "title": lane["title"],
        "botUsername": lane["bot_username"],
        "apiKey": lane["api_key"],
        "defaultChatId": lane["default_chat_id"],
        "enabled": bool(lane["enabled"]),
        "receiveMode": lane.get("receive_mode") or "hub",
        "transport": lane.get("transport") or "telegram",
        "createdAt": lane["created_at"],
        "keyRotatedAt": int(db.get_lane_state(lane["slug"], "key_rotated_at") or 0) or None,
        "deliveryMode": mode,
        "operatorChatId": db.get_lane_state(lane["slug"], "operator_chat_id") or "",
        # Button presses go here; the secret itself is shown only when made.
        "callbackWebhook": lane.get("callback_webhook") or "",
        "callbackSecretSet": bool(lane.get("callback_secret")),
        "webhookUrl": (_receiver_url(lane) if mode == "webhook" and not messenger.is_messenger(lane)
                       and not meet.is_meet(lane) else None),
        "polling": runtime.polling(lane["slug"]),
        "webhookLost": webhook_lost(lane["slug"]),  # {url, since} while updates go elsewhere
        "chatGone": chat_gone(lane["slug"]),  # {error, since} while Telegram says the chat is gone
        "storedMessages": db.count_messages(lane["slug"]),
        # Lanes of the same bot (one per chat) — and the chats it was seen in by
        # any of them, so a new lane of an existing bot can be bound by a click.
        "botLanes": [other["slug"] for other in siblings if other["slug"] != lane["slug"]],
        "seenChats": db.seen_chats([other["slug"] for other in siblings] or lane["slug"]),
        "autopilot": get_autopilot_state(lane["slug"]),
    }


async def canonical_chat_id(bot_token: str, raw: str) -> str:
    """Check a chat id typed/clicked in the panel against Telegram (getChat as
    the lane's bot) and return the id Telegram reports. Fixes ids pasted
    without the supergroup `-100` prefix and resolves @channelname. Empty
    stays empty (unbinding). A 422 when the bot can't see the chat — binding
    to it would only fail later on every /send with "chat not found"."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        chat = await telegram.resolve_chat(bot_token, raw)
    except telegram.TelegramError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Telegram does not know chat {raw} for this bot ({exc.description}) — "
                   "add the bot to the chat first and check the id (supergroups start with -100)",
        )
    return str(chat.get("id", raw))


def remember_chat_alias(slug: str, raw: str, canonical: str) -> None:
    """Keep the @handle the operator typed, so agents may still pass it as chatId."""
    raw = (raw or "").strip()
    db.set_lane_state(slug, "chat_alias", raw if raw and raw != canonical and not telegram.is_numeric_chat_id(raw) else "")


class LaneCreate(BaseModel):
    slug: str = ""  # optional — derived from the bot's username when empty
    title: str = ""
    bot_token: str = Field(default="", alias="botToken")
    # Reuse the token of a bot the hub already has (the slug of any of its
    # lanes) — adding a known bot to another chat needs no token pasting, and
    # the token never travels to the browser.
    from_lane: str = Field(default="", alias="fromLane")
    default_chat_id: str = Field(default="", alias="defaultChatId")
    # None = auto: the hub receives the bot's updates unless another system
    # already does (then the lane becomes send_only). 'hub' = take the webhook
    # over even so; 'send_only' = never touch it.
    receive_mode: Literal["hub", "send_only"] | None = Field(default=None, alias="receiveMode")
    # 'messenger' = a Facebook Messenger group read by the browser extension:
    # no bot token; `botName` is the bot account's name as Messenger shows it,
    # `defaultChatId` the thread id or its messenger.com/t/<id> URL.
    # 'meet' = live Google Meet captions read by the browser extension
    # (HUB_MEET=1): no bot token, no chat to bind — the lane gets its own.
    transport: Literal["telegram", "messenger", "meet"] = "telegram"
    bot_name: str = Field(default="", alias="botName", max_length=100)

    model_config = {"populate_by_name": True}


def derive_slug(bot_username: str) -> str:
    """Auto-slug from a bot username: '@denis_team_bot' → 'denis_team',
    made unique against existing lanes and reserved names."""
    base = re.sub(r"[^a-z0-9_-]", "", (bot_username or "").lower())
    for suffix in ("_bot", "-bot", "bot"):
        if base.endswith(suffix) and len(base) > len(suffix):
            base = base[: -len(suffix)]
            break
    base = base.strip("_-")[:28] or "lane"
    if not re.match(r"^[a-z0-9]", base):
        base = f"x{base}"
    candidate, i = base, 2
    while candidate in db.RESERVED_SLUGS or db.get_lane(candidate):
        candidate, i = f"{base}-{i}", i + 1
    return candidate


class LaneUpdate(BaseModel):
    title: str | None = None
    bot_token: str | None = Field(default=None, alias="botToken")
    default_chat_id: str | None = Field(default=None, alias="defaultChatId")
    enabled: bool | None = None
    operator_chat_id: str | None = Field(default=None, alias="operatorChatId")
    receive_mode: Literal["hub", "send_only"] | None = Field(default=None, alias="receiveMode")
    bot_name: str | None = Field(default=None, alias="botName", max_length=100)  # Messenger lanes
    autopilot_owner: str | None = Field(default=None, alias="autopilotOwner")
    autopilot: AutopilotUpdate | None = None
    # https URL that inline button presses are forwarded to; '' = stop forwarding.
    callback_webhook: str | None = Field(default=None, alias="callbackWebhook", max_length=2048)
    rotate_callback_secret: bool = Field(default=False, alias="rotateCallbackSecret")

    model_config = {"populate_by_name": True}


class AutopilotUpdate(BaseModel):
    on: bool | None = None


class ChatRename(BaseModel):
    name: str = Field(default="", max_length=80)


@router.patch("/chats/{chat_id}")
async def chats_rename(chat_id: str, req: ChatRename, hub_session: str | None = Cookie(default=None)) -> dict:
    """Give a chat a panel name (empty = use Telegram's title again)."""
    require_admin(hub_session)
    if not telegram.is_numeric_chat_id(chat_id):
        raise HTTPException(status_code=422, detail="chat id must be numeric")
    db.set_chat_name(chat_id, req.name)
    return {"chatId": chat_id, "name": req.name.strip() or None}


class AdminSend(BaseModel):
    text: str = Field(min_length=1, max_length=64000)
    chat_id: str | None = Field(default=None, alias="chatId")

    model_config = {"populate_by_name": True}


@router.get("/lanes")
async def lanes_list(hub_session: str | None = Cookie(default=None)) -> dict:
    require_admin(hub_session)
    return {
        "lanes": [_lane_view(lane) for lane in db.list_lanes()],
        # Every chat any bot has seen, with the lanes that saw it — the
        # "New chat" picker lists the groups nobody is bound to yet.
        "seenChats": db.seen_chats_with_lanes(),
        # Names the operator gave chats; the panel shows them instead of the
        # Telegram title.
        "chatNames": db.chat_names(),
    }


def _bot_token_of(bot_token: str, from_lane: str) -> str:
    """The token from the request: pasted, or taken from a lane of a known bot."""
    token = (bot_token or "").strip()
    if (from_lane or "").strip():
        if token:
            raise HTTPException(status_code=422, detail="pass either botToken or fromLane, not both")
        source = db.get_lane(from_lane.strip().lower())
        if not source:
            raise HTTPException(status_code=404, detail=f"no lane '{from_lane}' to take the bot from")
        token = source["bot_token"]
    if not token:
        raise HTTPException(status_code=422, detail="botToken (or fromLane) is required")
    return token


async def _get_me_or_422(token: str) -> dict:
    try:
        return await telegram.get_me(token)
    except telegram.TelegramError as exc:
        raise HTTPException(status_code=422, detail=f"bot token rejected by Telegram: {exc}")


class BotCheck(BaseModel):
    bot_token: str = Field(default="", alias="botToken")
    from_lane: str = Field(default="", alias="fromLane")
    chat_id: str = Field(default="", alias="chatId")

    model_config = {"populate_by_name": True}


@router.post("/bot-check")
async def bot_check(req: BotCheck, hub_session: str | None = Cookie(default=None)) -> dict:
    """Pre-flight for "Add bot": which bot the token is, and whether it is in
    the chat yet and an admin there. Read-only — the panel polls it while the
    operator adds the bot to the group in Telegram, and enables "Add bot" once
    `inChat` turns true. `chatId` is the id to create the lane with (it changes
    when the first admin promotion turns a basic group into a supergroup)."""
    require_admin(hub_session)
    token = _bot_token_of(req.bot_token, req.from_lane)
    me = await _get_me_or_422(token)
    raw = req.chat_id.strip()
    out = {
        "bot": {
            "username": me.get("username", ""),
            "name": me.get("first_name", ""),
            # privacy mode off. Bot-wide, so no proof that the bot hears everyone in THIS
            # group: only admin status (isAdmin) is
            "readsAllMessages": bool(me.get("can_read_all_group_messages")),
        },
        "chatId": raw,
        "chat": None,
        "status": "not_found",
        "inChat": False,
        "isAdmin": False,
        "error": "",
        "knownLanes": [lane["slug"] for lane in db.bot_lanes(token)],
        "alreadyInChat": "",
    }
    if not raw:
        return out
    try:
        chat = await telegram.resolve_chat(token, raw)
        cid = str(chat.get("id", raw))
        out["chatId"] = cid
        out["chat"] = {"id": cid, "title": chat.get("title") or chat.get("first_name") or "", "type": chat.get("type", "")}
        member = await telegram.get_chat_member(token, cid, telegram.bot_id_from_token(token) or me["id"])
    except telegram.TelegramError as exc:
        out["error"] = exc.description
        return out
    status = member.get("status", "")
    out["status"] = status
    out["inChat"] = status in ("creator", "administrator", "member") or (
        status == "restricted" and bool(member.get("is_member"))
    )
    out["isAdmin"] = status in ("creator", "administrator")
    for lane in db.bot_lanes(token):
        if str(lane["default_chat_id"]) in (raw, out["chatId"]):
            out["alreadyInChat"] = lane["slug"]
    return out


@router.post("/lanes", status_code=201)
async def lanes_create(req: LaneCreate, hub_session: str | None = Cookie(default=None)) -> dict:
    require_admin(hub_session)
    slug = req.slug.strip().lower()
    if slug:
        if not SLUG_RE.match(slug):
            raise HTTPException(status_code=422, detail="slug must match [a-z0-9][a-z0-9_-]{0,31}")
        if slug in db.RESERVED_SLUGS:
            raise HTTPException(status_code=422, detail=f"slug '{slug}' is reserved")
        if db.get_lane(slug):
            raise HTTPException(status_code=409, detail="lane already exists")
    if req.transport == "messenger":
        return _create_messenger_lane(slug, req)
    if req.transport == "meet":
        return _create_meet_lane(slug, req)
    token = _bot_token_of(req.bot_token, req.from_lane)
    me = await _get_me_or_422(token)
    if not slug:
        slug = derive_slug(me.get("username", ""))
    lane_dict = db.create_lane(
        slug=slug,
        title=req.title.strip() or me.get("first_name", ""),
        bot_token=token,
        bot_username=me.get("username", ""),
        # A lane binds to exactly one chat and posts only there. It starts
        # UNBOUND unless a chat is passed explicitly — the admin binds it by
        # clicking the chat under "seen chats" once the bot has been added and
        # a message posted. No silent inherit of a hub-wide chat (that was the
        # footgun that sent bots into the wrong chat).
        default_chat_id=await canonical_chat_id(token, req.default_chat_id),
        receive_mode=req.receive_mode or "hub",
    )
    remember_chat_alias(slug, req.default_chat_id, lane_dict["default_chat_id"])
    warning = await runtime.sync_lane(lane_dict, take_over=req.receive_mode == "hub")
    lane_dict = db.get_lane(slug) or lane_dict  # sync may have switched it to send_only
    view = _lane_view(lane_dict)
    if warning:
        view["warning"] = warning
    return view


def _messenger_thread_or_422(raw: str) -> str:
    raw = (raw or "").strip()
    thread = messenger.thread_id(raw)
    if raw and not thread:
        raise HTTPException(status_code=422, detail="paste the group's messenger.com/t/<id> link or its numeric id")
    return thread


def _create_messenger_lane(slug: str, req: LaneCreate) -> dict:
    name = req.bot_name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="botName (the bot account's name in Messenger) is required")
    if not slug:
        slug = derive_slug(name.replace(" ", "_"))
    lane = db.create_lane(
        slug=slug,
        title=req.title.strip() or name,
        bot_token=messenger.placeholder_token(slug),
        bot_username=name,
        default_chat_id=_messenger_thread_or_422(req.default_chat_id),
        transport="messenger",
    )
    return _lane_view(lane)


def _create_meet_lane(slug: str, req: LaneCreate) -> dict:
    if not settings.meet_enabled:
        raise HTTPException(status_code=422, detail="Meet lanes are off on this hub (HUB_MEET=1 turns them on)")
    if not slug:
        slug = "meet"
        if db.get_lane(slug):
            raise HTTPException(status_code=409, detail="lane 'meet' already exists — pick a slug")
    lane = db.create_lane(
        slug=slug,
        title=req.title.strip() or "Google Meet",
        bot_token=meet.placeholder_token(slug),
        bot_username=req.bot_name.strip() or "Meet",
        default_chat_id=meet.pseudo_chat_id(slug),
        transport="meet",
    )
    return _lane_view(lane)


def _callback_fields(lane: dict, req: LaneUpdate) -> dict:
    """Lane columns for the button-press webhook. Setting the first URL or
    rotating makes a new secret; clearing the URL drops the secret too."""
    if req.callback_webhook is None and not req.rotate_callback_secret:
        return {}
    if messenger.is_messenger(lane) or meet.is_meet(lane):
        raise HTTPException(status_code=422, detail="only a Telegram lane has buttons")
    url = lane.get("callback_webhook") or ""
    if req.callback_webhook is not None:
        url = req.callback_webhook.strip()
        parts = urlsplit(url)
        if url and (parts.scheme != "https" or not parts.netloc or any(c.isspace() for c in url)):
            raise HTTPException(status_code=422, detail="callbackWebhook must be an https:// URL")
    if not url:
        if req.rotate_callback_secret:
            raise HTTPException(status_code=422, detail="set callbackWebhook before making a secret")
        return {"callback_webhook": "", "callback_secret": ""}
    fields = {"callback_webhook": url}
    if req.rotate_callback_secret or not lane.get("callback_secret"):
        fields["callback_secret"] = db.new_callback_secret()
    return fields


@router.patch("/lanes/{slug}")
async def lanes_update(slug: str, req: LaneUpdate, hub_session: str | None = Cookie(default=None)) -> dict:
    require_admin(hub_session)
    lane = db.get_lane(slug)
    if not lane:
        raise HTTPException(status_code=404, detail="unknown lane")
    fields: dict = _callback_fields(lane, req)
    # returned once, in this answer only: lane listings never carry it
    new_callback_secret = fields.get("callback_secret") or None
    if req.title is not None:
        fields["title"] = req.title.strip()
    if req.enabled is not None:
        fields["enabled"] = int(req.enabled)
    if req.operator_chat_id is not None:
        db.set_lane_state(slug, "operator_chat_id", req.operator_chat_id.strip())
    if req.autopilot_owner is not None:
        db.set_lane_state(slug, "autopilot_owner", req.autopilot_owner.lstrip("@").strip())
    if req.autopilot is not None:
        if req.autopilot.on is False:
            await set_autopilot_off(lane, reason="from the panel", now=int(time.time()))
        elif req.autopilot.on is True:
            raise HTTPException(
                status_code=422,
                detail="autopilot can only be switched on from the bot's computer",
            )
    if meet.is_meet(lane):
        if req.bot_token is not None or req.receive_mode is not None or req.default_chat_id is not None:
            raise HTTPException(status_code=422, detail="a Meet lane has no bot token, webhook or chat to bind")
        if req.bot_name is not None and req.bot_name.strip():
            fields["bot_username"] = req.bot_name.strip()
        return _lane_view(db.update_lane(slug, fields) or lane)
    if messenger.is_messenger(lane):
        if req.bot_token is not None or req.receive_mode is not None:
            raise HTTPException(status_code=422, detail="a Messenger lane has no bot token or webhook")
        if req.bot_name is not None:
            if not req.bot_name.strip():
                raise HTTPException(status_code=422, detail="botName can't be empty")
            fields["bot_username"] = req.bot_name.strip()
        if req.default_chat_id is not None:
            fields["default_chat_id"] = _messenger_thread_or_422(req.default_chat_id)
        return _lane_view(db.update_lane(slug, fields) or lane)
    if req.bot_token is not None:
        token = req.bot_token.strip()
        try:
            me = await telegram.get_me(token)
        except telegram.TelegramError as exc:
            raise HTTPException(status_code=422, detail=f"bot token rejected by Telegram: {exc}")
        fields["bot_token"] = token
        fields["bot_username"] = me.get("username", "")
    if req.default_chat_id is not None:
        fields["default_chat_id"] = await canonical_chat_id(
            fields.get("bot_token", lane["bot_token"]), req.default_chat_id
        )
        remember_chat_alias(slug, req.default_chat_id, fields["default_chat_id"])
        if fields["default_chat_id"] != (lane.get("default_chat_id") or "").strip():
            clear_chat_gone(slug)
    take_over = False
    if req.receive_mode is not None and req.receive_mode != (lane.get("receive_mode") or "hub"):
        # Who receives the updates is a property of the bot, not of one chat:
        # all lanes of the bot switch together.
        for other in db.bot_lanes(lane["bot_token"]):
            db.update_lane(other["slug"], {"receive_mode": req.receive_mode})
            db.delete_lane_state(other["slug"], "wake_cursor")  # the two modes find mentions differently
        take_over = req.receive_mode == "hub"  # the operator chose to take the webhook
    elif req.receive_mode == "hub" and webhook_lost(slug):
        take_over = True  # a hub lane the watchdog saw lose its webhook: take it back
    old_token = lane["bot_token"]
    lane = db.update_lane(slug, fields)
    assert lane is not None
    if lane["bot_token"] != old_token and db.bot_lanes(old_token):
        await runtime.sync_bot(old_token, released=(slug,))  # the old bot's other lanes keep receiving
    warning = await runtime.sync_lane(lane, take_over=take_over)
    lane = db.get_lane(slug) or lane
    view = _lane_view(lane)
    if warning:
        view["warning"] = warning
    if new_callback_secret:
        view["callbackSecret"] = new_callback_secret
    return view


@router.post("/lanes/{slug}/rotate-key")
async def lanes_rotate_key(slug: str, hub_session: str | None = Cookie(default=None)) -> dict:
    require_admin(hub_session)
    if not db.get_lane(slug):
        raise HTTPException(status_code=404, detail="unknown lane")
    return {"apiKey": db.rotate_lane_key(slug)}


@router.delete("/lanes/{slug}")
async def lanes_delete(slug: str, hub_session: str | None = Cookie(default=None)) -> dict:
    require_admin(hub_session)
    lane = db.get_lane(slug)
    if not lane:
        raise HTTPException(status_code=404, detail="unknown lane")
    db.delete_lane(slug)
    await runtime.remove_lane(lane)
    return {"ok": True, "note": "lane removed; message history kept"}


@router.get("/lanes/{slug}/webhook-info")
async def lanes_webhook_info(slug: str, hub_session: str | None = Cookie(default=None)) -> dict:
    require_admin(hub_session)
    lane = db.get_lane(slug)
    if not lane:
        raise HTTPException(status_code=404, detail="unknown lane")
    if messenger.is_messenger(lane) or meet.is_meet(lane):
        raise HTTPException(status_code=422, detail=f"a {lane['transport'].capitalize()} lane has no webhook")
    try:
        return await telegram.get_webhook_info(lane["bot_token"])
    except telegram.TelegramError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.post("/lanes/{slug}/send")
async def lanes_send(slug: str, req: AdminSend, hub_session: str | None = Cookie(default=None)) -> dict:
    require_admin(hub_session)
    lane = db.get_lane(slug)
    if not lane:
        raise HTTPException(status_code=404, detail="unknown lane")
    return await perform_send(lane, req.text, req.chat_id)


# --- hub settings: project chat prefill + spend budgets --------------------


class SettingsUpdate(BaseModel):
    project_chat_id: str | None = Field(default=None, alias="projectChatId")
    budget_5h_usd: float | None = Field(default=None, alias="budget5hUsd")
    budget_week_usd: float | None = Field(default=None, alias="budgetWeekUsd")

    model_config = {"populate_by_name": True}


def budget_caps() -> dict:
    """Admin-set spend budgets (USD) for the 5h and weekly windows; 0 = unset."""
    return {
        "h5Usd": float(db.get_hub_state("budget_5h_usd") or 0),
        "weekUsd": float(db.get_hub_state("budget_week_usd") or 0),
    }


@router.get("/lanes/{slug}/logs")
async def lanes_logs(slug: str, hub_session: str | None = Cookie(default=None)) -> dict:
    require_admin(hub_session)
    if not db.get_lane(slug):
        raise HTTPException(status_code=404, detail="unknown lane")
    ctx = int(db.get_lane_state(slug, "last_ctx_tokens") or 0)
    return {"slug": slug, "logs": db.query_lane_logs(slug), "ctxTokens": ctx}


@router.get("/settings")
async def settings_get(hub_session: str | None = Cookie(default=None)) -> dict:
    require_admin(hub_session)
    caps = budget_caps()
    return {
        # `project_chat_id` no longer routes any message — each lane is bound to
        # its own chat. It survives only as an optional prefill when binding.
        "projectChatId": db.get_hub_state("project_chat_id") or "",
        "budget5hUsd": caps["h5Usd"],
        "budgetWeekUsd": caps["weekUsd"],
    }


@router.patch("/settings")
async def settings_update(req: SettingsUpdate, hub_session: str | None = Cookie(default=None)) -> dict:
    require_admin(hub_session)
    if req.project_chat_id is not None:
        db.set_hub_state("project_chat_id", req.project_chat_id.strip())
    if req.budget_5h_usd is not None:
        db.set_hub_state("budget_5h_usd", str(max(0.0, req.budget_5h_usd)))
    if req.budget_week_usd is not None:
        db.set_hub_state("budget_week_usd", str(max(0.0, req.budget_week_usd)))
    return await settings_get(hub_session)


@router.get("/feed")
async def admin_feed(
    limit: int = 100,
    order: str = "desc",
    sinceDate: int = 0,
    chatId: int | None = None,
    hub_session: str | None = Cookie(default=None),
) -> dict:
    require_admin(hub_session)
    limit = max(1, min(limit, 500))
    if order not in ("asc", "desc"):
        order = "desc"
    rows = db.query_feed(sinceDate, limit, order, chatId)
    return {"messages": rows, "count": len(rows), "chats": db.seen_chats()}


# --- speech-to-text transcripts ------------------------------------------


class BackfillRequest(BaseModel):
    hours: int = Field(default=72, ge=1, le=720)


@router.post("/transcripts/backfill")
async def backfill_transcripts(
    req: BackfillRequest = Body(default_factory=BackfillRequest),
    hub_session: str | None = Cookie(default=None),
) -> dict:
    require_admin(hub_session)
    if not settings.stt_enabled:
        raise HTTPException(status_code=503, detail="STT service is not configured (HUB_STT_URL is not set)")
    since_ts = int(time.time()) - req.hours * 3600
    queued = db.backfill_transcripts(since_ts, settings.stt_max_seconds)
    return {"queued": queued}


@router.get("/transcripts")
async def list_transcripts(
    status: str | None = None,
    limit: int = 50,
    hub_session: str | None = Cookie(default=None),
) -> dict:
    require_admin(hub_session)
    if not settings.stt_enabled:
        raise HTTPException(status_code=503, detail="STT service is not configured (HUB_STT_URL is not set)")
    rows = db.list_transcripts(status=status, limit=limit)
    out = [
        {
            "fileUniqueId": r["file_unique_id"],
            "laneSlug": r["lane_slug"],
            "fileId": r["file_id"],
            "kind": r["kind"],
            "duration": r["duration"],
            "status": r["status"],
            "text": r["text"],
            "language": r["language"],
            "error": r["error"],
            "attempts": r["attempts"],
            "nextTryAt": r["next_try_at"],
            "createdAt": r["created_at"],
            "updatedAt": r["updated_at"],
        }
        for r in rows
    ]
    return {"transcripts": out, "count": len(out)}
