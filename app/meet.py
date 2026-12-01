"""Meet lanes: live captions of a Google Meet call, read by a browser extension.

The operator turns on captions in Meet (only they see them). The extension
reads the finished caption lines with the speakers' names and pushes them to
the hub (POST /{lane}/meet/ingest). They are stored like chat messages, so
/feed and /messages work unchanged: an assistant session reads the call as it
goes and answers with short hints.

A hint is /send on the lane: it never reaches the call. It is queued like a
Messenger draft, and the extension shows it in a small panel in the corner of
the Meet tab (GET /meet/hints). Nothing is typed into Meet, no audio is
recorded, and the lane never posts anywhere.

A Meet lane keeps a placeholder bot token (`meet:<slug>`) and a pseudo chat id
of its own (negative, unique per lane), so the merged feed never mixes two
lanes' calls and nothing keyed by bot token takes it for a Telegram bot.
"""
from __future__ import annotations

import json
import re
import time
from typing import Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from . import db
from .config import settings
from .messenger import message_number

TOKEN_PREFIX = "meet:"
LINES_MAX = 500
LINE_TEXT_MAX = 4000

# A Meet code as it shows in the address: abc-defg-hij.
MEETING_RE = re.compile(r"^[a-z]{3}-[a-z]{4}-[a-z]{3}$")

router = APIRouter()


def is_meet(lane: dict | None) -> bool:
    return bool(lane) and (lane.get("transport") or "telegram") == "meet"


def is_meet_token(bot_token: str | None) -> bool:
    return (bot_token or "").startswith(TOKEN_PREFIX)


def placeholder_token(slug: str) -> str:
    return f"{TOKEN_PREFIX}{slug}"


def pseudo_chat_id(slug: str) -> str:
    """The lane's own chat id: negative like a Telegram group's, and unique
    per lane — the feed merges rows by chat id across lanes, so two Meet
    lanes must never share one."""
    return str(-message_number(f"{TOKEN_PREFIX}{slug}"))


def meeting_code(raw: str) -> str:
    """The meeting code from a pasted code or meet.google.com URL; '' if none."""
    m = re.search(r"([a-z]{3}-[a-z]{4}-[a-z]{3})(?:[/?#].*)?$", (raw or "").strip().lower())
    return m.group(1) if m else ""


def _chat_title(meeting: str, title: str) -> str:
    title = (title or "").strip()
    return f"Meet {meeting}" + (f" · {title[:150]}" if title else "")


def _next_update_id(lane_slug: str) -> int:
    n = int(db.get_lane_state(lane_slug, "meet_update_id") or 0) + 1
    db.set_lane_state(lane_slug, "meet_update_id", str(n))
    return n


def current_meeting(lane_slug: str) -> dict | None:
    raw = db.get_lane_state(lane_slug, "meet_current")
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def prune(lane: dict, keep_days: int | None = None) -> int:
    """Drop this lane's call lines older than HUB_MEET_KEEP_DAYS (0 = keep
    all). A call is a conversation with people outside the team: it is kept
    only as long as it is useful."""
    days = settings.meet_keep_days if keep_days is None else keep_days
    if days <= 0:
        return 0
    cutoff = int(time.time()) - days * 86400
    conn = db.connect()
    try:
        with conn:
            return conn.execute("DELETE FROM messages WHERE lane_slug = ? AND date < ?",
                                (lane["slug"], cutoff)).rowcount
    finally:
        conn.close()


def ingest(lane: dict, meeting: str, title: str, lines: list[dict]) -> int:
    """Store finished caption lines. Each: {id, from, text, date?, own?}.
    Re-sending a known id refreshes its text (the extension may cut a long
    line in parts or correct it) without making a new row. Returns how many
    rows are new."""
    chat_id = int(lane["default_chat_id"])
    chat_title = _chat_title(meeting, title or (current_meeting(lane["slug"]) or {}).get("title", ""))
    now = int(time.time())
    new = 0
    for line in lines:
        message_id = message_number(f"{meeting}|{line['id']}")
        old = db.existing_message(lane["slug"], chat_id, message_id)
        speaker = (line.get("from") or "").strip() or "?"
        db.store_message(
            lane_slug=lane["slug"],
            update_id=old["update_id"] if old else _next_update_id(lane["slug"]),
            message_id=message_id,
            chat_id=chat_id,
            chat_title=chat_title,
            from_user=speaker,
            text=line.get("text") or "",
            date=(old or {}).get("date") or int(line.get("date") or now),
            # the operator's own words: the panel and the assistant tell them
            # apart from the other participants by this name
            from_username="you" if line.get("own") else None,
            from_is_bot=False,
        )
        new += 0 if old else 1
    if new:
        db.set_lane_state(lane["slug"], "meet_last_line", str(now))
    return new


def event(lane: dict, meeting: str, kind: str, title: str = "") -> dict:
    """A call starts or ends: a service row in the feed (so the assistant sees
    where a call begins and ends) and the lane's current meeting."""
    now = int(time.time())
    cur = current_meeting(lane["slug"])
    if kind == "start":
        if cur and cur.get("meeting") == meeting:
            return cur  # a reload of the same call: no second "started" row
        cur = {"meeting": meeting, "title": (title or "").strip()[:150], "since": now}
        db.set_lane_state(lane["slug"], "meet_current", json.dumps(cur))
        for hint in db.list_drafts(lane["slug"], limit=500):  # hints of an earlier call are stale
            db.set_draft_status(lane["slug"], hint["id"], "dismissed")
        text = "[meeting started]"
    else:
        if not cur or cur.get("meeting") != meeting:
            return {"meeting": meeting, "ended": True}
        db.delete_lane_state(lane["slug"], "meet_current")
        text = "[meeting ended]"
        title = title or cur.get("title", "")
    db.store_message(
        lane_slug=lane["slug"],
        update_id=_next_update_id(lane["slug"]),
        message_id=message_number(f"{meeting}|{kind}|{now}"),
        chat_id=int(lane["default_chat_id"]),
        chat_title=_chat_title(meeting, title),
        from_user="LaneHub",
        text=text,
        date=now,
        from_username="lanehub",
        from_is_bot=True,
    )
    prune(lane)
    return cur if kind == "start" else {"meeting": meeting, "ended": True}


def info(lane: dict) -> dict:
    return {
        "lane": lane["slug"],
        "transport": "meet",
        "title": lane.get("title") or "",
        "defaultChatId": lane["default_chat_id"] or None,
        "current": current_meeting(lane["slug"]),
        "lastLineAt": int(db.get_lane_state(lane["slug"], "meet_last_line") or 0) or None,
        # when the extension last pushed lines: "is anyone reading?"
        "extensionSeen": int(db.get_lane_state(lane["slug"], "extension_seen") or 0) or None,
        "openHints": db.list_drafts(lane["slug"]),
        "storedMessages": db.count_messages(lane["slug"]),
        "keepDays": settings.meet_keep_days,
    }


# --- routes (the extension) -----------------------------------------------------


def _meet_lane(lane_slug: str, token: str) -> dict:
    from .routes_bridge import _auth_lane  # routes_bridge imports this module

    lane = _auth_lane(lane_slug, token)
    if not is_meet(lane):
        raise HTTPException(status_code=400, detail="not a Meet lane")
    return lane


def _code_or_422(raw: str) -> str:
    code = (raw or "").strip().lower()
    if not MEETING_RE.match(code):
        raise HTTPException(status_code=422, detail="meeting must be a Meet code like abc-defg-hij")
    return code


class MeetLine(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    from_user: str = Field(default="", alias="from", max_length=200)
    text: str = Field(min_length=1, max_length=LINE_TEXT_MAX)
    date: int | None = None
    own: bool = False

    model_config = {"populate_by_name": True}


class MeetIngest(BaseModel):
    meeting: str = Field(max_length=40)
    title: str = Field(default="", max_length=200)
    lines: list[MeetLine] = Field(default_factory=list, max_length=LINES_MAX)


class MeetEvent(BaseModel):
    meeting: str = Field(max_length=40)
    kind: Literal["start", "end"]
    title: str = Field(default="", max_length=200)


class HintUpdate(BaseModel):
    status: Literal["shown", "dismissed"]


@router.get("/{lane_slug}/meet/status")
async def meet_status(lane_slug: str, x_bridge_token: str = Header(default="")) -> dict:
    return info(_meet_lane(lane_slug, x_bridge_token))


@router.post("/{lane_slug}/meet/ingest")
async def meet_ingest(lane_slug: str, req: MeetIngest, x_bridge_token: str = Header(default="")) -> dict:
    """Finished caption lines of the call. A known id updates its line in place."""
    lane = _meet_lane(lane_slug, x_bridge_token)
    meeting = _code_or_422(req.meeting)
    db.set_lane_state(lane_slug, "extension_seen", str(int(time.time())))
    new = ingest(lane, meeting, req.title, [line.model_dump(by_alias=True) for line in req.lines])
    return {"ok": True, "new": new}


@router.post("/{lane_slug}/meet/event")
async def meet_event(lane_slug: str, req: MeetEvent, x_bridge_token: str = Header(default="")) -> dict:
    lane = _meet_lane(lane_slug, x_bridge_token)
    db.set_lane_state(lane_slug, "extension_seen", str(int(time.time())))
    cur = event(lane, _code_or_422(req.meeting), req.kind, req.title)
    return {"ok": True, "current": cur if req.kind == "start" else None}


@router.get("/{lane_slug}/meet/hints")
async def meet_hints(lane_slug: str, x_bridge_token: str = Header(default="")) -> dict:
    """Hints for the corner panel, oldest first: pending = not shown yet,
    filled = already on screen."""
    lane = _meet_lane(lane_slug, x_bridge_token)
    return {"hints": db.list_drafts(lane["slug"])}


@router.post("/{lane_slug}/meet/hints/{hint_id}")
async def meet_hint_update(lane_slug: str, hint_id: int, req: HintUpdate,
                           x_bridge_token: str = Header(default="")) -> dict:
    """shown: on screen in the panel; dismissed: the operator closed it."""
    lane = _meet_lane(lane_slug, x_bridge_token)
    status = "filled" if req.status == "shown" else "dismissed"
    if not db.set_draft_status(lane["slug"], hint_id, status):
        hint = db.get_draft(lane["slug"], hint_id)
        if not hint:
            raise HTTPException(status_code=404, detail="unknown hint")
        if hint["status"] == "filled" and status == "filled":
            return {"ok": True}
        raise HTTPException(status_code=409, detail=f"hint is already {hint['status']}")
    return {"ok": True}
