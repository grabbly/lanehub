"""Per-bot delivery runtime.

Keeps every bot the hub receives for wired to Telegram in the configured
delivery mode:

- webhook: registers `{public_base_url}/{slug}/webhook` with the lane's secret;
  Telegram pushes updates, no background task needed.
- polling: runs one asyncio getUpdates long-poll task per bot (works without
  a public URL — laptops, NAT'd VPS, local testing).
- off: no Telegram delivery at all (tests).

A Telegram bot has ONE webhook, but one bot may serve several lanes — one per
chat it sits in. The hub registers the webhook once, at the bot's *receiver*
lane (its oldest enabled lane), and `ingest_update` files each update under
the lane bound to the update's chat. So the same bot can be added to any
number of chats, each with its own lane, key and history.

`sync_lane` is called at startup for every lane and again whenever a lane is
created/updated/deleted from the admin API, so the runtime always reflects the
database. A bot whose updates belong to another system (`send_only`) is never
touched: the hub doesn't set, delete or poll its webhook.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import httpx

from . import db, meet, messenger, operator, telegram
from .autopilot import autopilot_check_pass, handle_incoming_update_commands
from .config import settings

LOG = logging.getLogger("lanehub.runtime")


def route_update(lane_slug: str, chat_id: int | None) -> list[str]:
    """Lanes an update received by `lane_slug`'s bot belongs to: every lane of
    that bot bound to the update's chat. A chat none of them is bound to (a DM,
    a chat the bot was just added to) stays with the receiving lane, so it
    shows up under the bot's seen chats, ready to be bound."""
    lane = db.get_lane(lane_slug)
    if not lane or chat_id is None:
        return [lane_slug]
    bound = [
        other["slug"] for other in db.bot_lanes(lane["bot_token"])
        if (other["default_chat_id"] or "").strip() == str(chat_id)
    ]
    return bound or [lane_slug]


def ingest_update(lane_slug: str, upd: dict) -> None:
    """Persist one Telegram update (poller or webhook) under the lane(s) bound
    to its chat. No-op without a message."""
    msg = upd.get("message") or upd.get("channel_post")
    if not msg:
        return
    chat = msg.get("chat", {})
    targets = route_update(lane_slug, chat.get("id"))  # before a migration rebinds the chat
    moved: list[str] = []
    if msg.get("migrate_to_chat_id") and chat.get("id") is not None:
        # The group became a supergroup under a new id: follow it, or every
        # later /send would fail with "chat not found".
        moved = db.migrate_chat(chat["id"], msg["migrate_to_chat_id"])
        if moved:
            LOG.info("chat %s migrated to %s; rebound lanes %s", chat["id"], msg["migrate_to_chat_id"], moved)
    chat_id_str = str(chat["id"]) if chat.get("id") is not None else ""
    if chat_id_str:
        for slug in targets:
            target_lane = db.get_lane(slug)
            if target_lane and (target_lane.get("default_chat_id") or "").strip() == chat_id_str:
                clear_chat_gone(slug)
    for slug in moved:
        clear_chat_gone(slug)
    media = telegram.extract_media(msg)
    for slug in targets:
        db.store_message(
            lane_slug=slug,
            update_id=upd["update_id"],
            message_id=msg.get("message_id"),
            chat_id=chat.get("id"),
            chat_title=chat.get("title") or chat.get("username"),
            from_user=telegram.extract_sender(msg),
            text=telegram.extract_text(msg),
            date=msg.get("date", 0),
            is_outgoing=False,
            media=media,
            **telegram.extract_author(msg),
        )
    if targets and settings.stt_enabled and media and media.get("kind") in ("voice", "audio", "video_note") and media.get("fileUniqueId"):
        fuid = media["fileUniqueId"]
        fid = media["fileId"]
        kind = media["kind"]
        size = media.get("size")
        duration = media.get("duration")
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
            lane_slug=targets[0],
            file_id=fid,
            kind=kind,
            duration=duration,
            status=status,
            error=error,
        )


# --- inline button presses ----------------------------------------------------

CALLBACK_TIMEOUT = 5.0
CALLBACK_FAILED = "Не получилось, попробуйте ещё раз"
# httpx transport for tests; None = the real network.
_callback_transport: httpx.AsyncBaseTransport | None = None


async def handle_callback_query(lane_slug: str, cq: dict) -> None:
    """A press on an inline button (callback_query) received by `lane_slug`'s
    bot. The lane bound to the button's chat forwards it to its callback
    webhook and the webhook's answer becomes the toast; without a webhook the
    press is only acknowledged. The message and its buttons stay as they are,
    so a button can be pressed again."""
    lane = db.get_lane(lane_slug)
    if not lane or not cq.get("id"):
        return
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    owner = next((
        other for other in (db.get_lane(slug) for slug in route_update(lane_slug, chat_id))
        if other and other["enabled"] and other.get("callback_webhook") and chat_id is not None
        and (other.get("default_chat_id") or "").strip() == str(chat_id)
    ), None)
    if owner is None:
        await telegram.answer_callback(lane["bot_token"], cq["id"])
        return
    sender = cq.get("from") or {}
    body = {
        "data": cq.get("data"),
        "chatId": chat_id,
        "messageId": msg.get("message_id"),
        "from": {
            "id": sender.get("id"),
            "username": sender.get("username"),
            "name": " ".join(filter(None, (sender.get("first_name"), sender.get("last_name")))),
        },
    }
    text, alert = CALLBACK_FAILED, False
    try:
        async with httpx.AsyncClient(transport=_callback_transport) as client:
            resp = await client.post(owner["callback_webhook"], json=body, timeout=CALLBACK_TIMEOUT,
                                     headers={"X-LaneHub-Secret": owner.get("callback_secret") or ""})
        if 200 <= resp.status_code < 300:
            try:
                reply = resp.json()
            except ValueError:
                reply = {}
            reply = reply if isinstance(reply, dict) else {}
            text, alert = str(reply.get("text") or ""), bool(reply.get("showAlert"))
        else:
            LOG.warning("lane %s: callback webhook answered HTTP %s", owner["slug"], resp.status_code)
    except Exception as exc:  # timeout, refused, bad URL — never the URL or secret in the log
        LOG.warning("lane %s: callback webhook failed: %s", owner["slug"], type(exc).__name__)
    await telegram.answer_callback(owner["bot_token"], cq["id"], text, show_alert=alert)


async def canonicalize_binding(lane: dict) -> dict:
    """Turn a lane bound by @channelname (pre-0.5 bindings) into its numeric
    chat id, which the /feed visibility filter and group-upgrade tracking need.
    The handle is kept as `chat_alias`, so an agent that still sends
    chatId="@name" isn't refused. Best effort: if Telegram can't be asked now
    the lane is returned unchanged and the next call retries."""
    bound = (lane.get("default_chat_id") or "").strip()
    if not bound or telegram.is_numeric_chat_id(bound):
        return lane
    try:
        chat = await telegram.resolve_chat(lane["bot_token"], bound)
    except telegram.TelegramError as exc:
        LOG.warning("lane %s: cannot resolve bound chat %s: %s", lane["slug"], bound, exc)
        return lane
    if chat.get("id") is None:
        return lane
    db.set_lane_state(lane["slug"], "chat_alias", bound)
    LOG.info("lane %s: bound chat %s resolved to %s", lane["slug"], bound, chat["id"])
    return db.update_lane(lane["slug"], {"default_chat_id": str(chat["id"])}) or lane


class LaneRuntime:
    def __init__(self) -> None:
        self._pollers: dict[str, asyncio.Task] = {}
        self._watchdog: asyncio.Task | None = None
        self._autopilot_task: asyncio.Task | None = None
        self._stt_task: asyncio.Task | None = None

    def webhook_url(self, slug: str) -> str:
        return f"{settings.public_base_url}/{slug}/webhook"

    async def sync_all(self) -> None:
        if self._autopilot_task is None or self._autopilot_task.done():
            self._autopilot_task = asyncio.create_task(self._autopilot_loop(), name="autopilot_check")
        for lane in db.list_lanes():
            await canonicalize_binding(lane)
        done: set[str] = set()
        for lane in db.list_lanes():
            if lane["bot_token"] not in done:
                done.add(lane["bot_token"])
                await self.sync_bot(lane["bot_token"])

    def hub_lane_of(self, url: str | None, slugs: list[str]) -> str | None:
        """Which of `slugs` the webhook `url` belongs to — at the hub's current
        address or at one listed in HUB_PREVIOUS_BASE_URLS. None for an empty
        or foreign url.

        Only an exact address counts: another hub with the same lane slugs and
        the same bot token (an old server brought back by a reboot) has the
        same `/{slug}/webhook` path, and must not pass for this one — or the
        two re-take the webhook from each other on every restart."""
        if not url:
            return None
        url = url.rstrip("/")
        bases = (settings.public_base_url, *settings.previous_base_urls)
        for slug in slugs:
            if any(base and url == f"{base}/{slug}/webhook" for base in bases):
                return slug
        return None

    def is_own_webhook(self, lane: dict, url: str | None) -> bool:
        """True when `url` is this hub's webhook for the lane's bot — at this
        lane or at another lane of the same bot."""
        slugs = {lane["slug"], *(other["slug"] for other in db.bot_lanes(lane["bot_token"]))}
        return self.hub_lane_of(url, sorted(slugs)) is not None

    def receiver(self, bot_token: str) -> dict | None:
        """The lane whose webhook URL receives this bot's updates for all of its
        lanes: the oldest enabled one. None if the bot is send-only here or
        every lane of it is disabled."""
        lanes = db.bot_lanes(bot_token)
        if any(lane.get("receive_mode") == "send_only" for lane in lanes):
            return None
        return next((lane for lane in lanes if lane["enabled"]), None)

    async def foreign_webhook(self, bot_token: str, slugs: list[str]) -> str | None:
        """The bot's webhook URL if another system (not this hub, at none of
        `slugs`) receives its updates, else None. Raises TelegramError when
        Telegram can't be asked."""
        info = await telegram.get_webhook_info(bot_token)
        url = (info or {}).get("url") or ""
        if url and self.hub_lane_of(url, slugs) is None:
            return url
        return None

    async def sync_lane(self, lane: dict, take_over: bool = False) -> str | None:
        """Bring the delivery of the lane's bot in line with the DB."""
        return await self.sync_bot(lane["bot_token"], take_over=take_over)

    async def sync_bot(self, bot_token: str, take_over: bool = False,
                       released: tuple[str, ...] = ()) -> str | None:
        """Bring one bot's delivery in line with its lanes' DB rows.

        A Telegram bot has ONE webhook, so setting ours takes the bot's updates
        (including users' DMs) away from whatever received them before. The hub
        therefore never touches the webhook of a `send_only` bot, and before
        setting or deleting it checks who owns it: if another system does, the
        bot's lanes are switched to `send_only` instead — unless `take_over`
        (the operator explicitly chose "hub receives").

        Lanes of one bot share its webhook: it is registered once, at the
        receiver lane, and each update is filed under the lane bound to its
        chat. When the hub owns the webhook, none of the bot's lanes needs to be
        send-only (0.5.4/0.5.5 made all but one so) — they are set back to hub.

        `released`: slugs of this bot's lanes just deleted — a webhook still
        pointing at one of them is ours, not another system's.

        Returns a warning string when something needs the operator's attention
        (the lane rows themselves are already saved) so callers can surface it."""
        if messenger.is_messenger_token(bot_token) or meet.is_meet_token(bot_token):
            return None  # the browser extension delivers, nothing to set up
        lanes = db.bot_lanes(bot_token)
        for slug in [*(lane["slug"] for lane in lanes), *released]:
            self._stop_poller(slug)
        mode = settings.resolved_delivery_mode()
        hub_lanes = [lane for lane in lanes if lane.get("receive_mode") != "send_only"]
        if mode == "off" or not hub_lanes:
            return None
        slugs = [*(lane["slug"] for lane in lanes), *released]
        if not take_over:
            try:
                foreign = await self.foreign_webhook(bot_token, slugs)
            except telegram.TelegramError as exc:
                LOG.warning("lanes %s: getWebhookInfo failed, webhook left as is: %s", slugs, exc)
                return f"could not check the bot's webhook ({exc}) — left it untouched; save the lane again later"
            if foreign:
                for lane in hub_lanes:
                    db.update_lane(lane["slug"], {"receive_mode": "send_only"})
                    db.delete_lane_state(lane["slug"], "wake_cursor")  # mentions are now found via the chat feed
                    db.delete_lane_state(lane["slug"], "webhook_lost")
                    db.add_lane_log(lane["slug"], "warn", f"the bot's updates go to {foreign}, not to this hub — "
                                    "the lane was switched to send-only", int(time.time()))
                LOG.warning("lanes %s: bot's updates go to %s — switched to send-only",
                            [lane["slug"] for lane in hub_lanes], foreign)
                return (f"this bot's updates already go to {foreign} — the lane was set to send-only so that "
                        "system keeps working. The bot still posts through the hub and reads the chat via "
                        "the other lanes' bots.")
        for lane in lanes:
            if lane.get("receive_mode") == "send_only":
                db.update_lane(lane["slug"], {"receive_mode": "hub"})
                db.delete_lane_state(lane["slug"], "wake_cursor")  # hub mode counts in update_ids
                LOG.info("lane %s: the hub receives its bot's updates — back to hub", lane["slug"])
        await self.register_commands(lanes)
        receiver = self.receiver(bot_token)
        if receiver is None:  # every lane of this bot is disabled
            try:
                await telegram.delete_webhook(bot_token)
            except telegram.TelegramError as exc:
                LOG.warning("lanes %s: deleteWebhook failed: %s", slugs, exc)
            return None
        slug = receiver["slug"]
        if mode == "webhook":
            if not settings.public_base_url:
                return "webhook mode but HUB_PUBLIC_BASE_URL is empty — lane will receive nothing"
            try:
                await telegram.set_webhook(bot_token, self.webhook_url(slug), receiver["webhook_secret"])
            except telegram.TelegramError as exc:
                LOG.warning("lane %s: setWebhook failed: %s", slug, exc)
                return f"setWebhook failed: {exc}"
            await self._delivery_restored(lanes)
            return None
        # polling: one poller per bot (a second getUpdates on the same token gets 409)
        try:
            await telegram.delete_webhook(bot_token)
        except telegram.TelegramError as exc:
            LOG.warning("lane %s: deleteWebhook failed (poller may 409): %s", slug, exc)
        self._pollers[slug] = asyncio.create_task(self._poll_loop(slug), name=f"poller:{slug}")
        await self._delivery_restored(lanes)
        return None

    async def remove_lane(self, lane: dict) -> None:
        """Stop delivery for a lane whose row was just deleted. Other lanes of
        the same bot keep receiving (the webhook moves to one of them); with
        none left, only a webhook that is ours is removed — never another
        system's."""
        self._stop_poller(lane["slug"])
        if messenger.is_messenger(lane) or meet.is_meet(lane):
            return
        if db.bot_lanes(lane["bot_token"]):
            await self.sync_bot(lane["bot_token"], released=(lane["slug"],))
            return
        if settings.resolved_delivery_mode() == "off" or lane.get("receive_mode") == "send_only":
            return
        try:
            if await self.foreign_webhook(lane["bot_token"], [lane["slug"]]):
                return
            await telegram.delete_webhook(lane["bot_token"])
        except telegram.TelegramError as exc:
            LOG.warning("lane %s: deleteWebhook on remove failed: %s", lane["slug"], exc)

    def polling(self, slug: str) -> bool:
        """True when the lane's bot is being polled (by whichever of its lanes
        holds the poller)."""
        lane = db.get_lane(slug)
        slugs = [other["slug"] for other in db.bot_lanes(lane["bot_token"])] if lane else [slug]
        return any((task := self._pollers.get(s)) and not task.done() for s in slugs)

    async def stop_all(self) -> None:
        if self._stt_task:
            self._stt_task.cancel()
            self._stt_task = None
        if self._autopilot_task:
            self._autopilot_task.cancel()
            self._autopilot_task = None
        for slug in list(self._pollers):
            self._stop_poller(slug)
        if self._watchdog:
            self._watchdog.cancel()
            self._watchdog = None

    def start_stt_worker(self) -> None:
        if settings.stt_enabled and (self._stt_task is None or self._stt_task.done()):
            self._stt_task = asyncio.create_task(self._stt_loop(), name="stt-worker")

    # --- webhook watchdog ------------------------------------------------
    #
    # The hub sets each bot's webhook at startup and when a lane is saved —
    # and nothing tells it when another system (an old copy of the hub with
    # the same bot token, revived by a reboot) sets its own afterwards. From
    # then on Telegram delivers every update there and the lane silently
    # receives nothing. The watchdog asks Telegram every few minutes and
    # raises the alarm. It never takes the webhook back from a foreign
    # address by itself: two systems doing that would fight over the bot.

    def start_watchdog(self) -> None:
        if settings.webhook_check_interval > 0 and settings.resolved_delivery_mode() != "off":
            self._watchdog = asyncio.create_task(self._watchdog_loop(), name="webhook-watchdog")

    async def _watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(settings.webhook_check_interval)
            try:
                await self.check_webhooks()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("webhook check failed: %s", exc)

    async def check_webhooks(self) -> None:
        """One watchdog round over every bot the hub receives for."""
        if settings.resolved_delivery_mode() == "off":
            return
        done: set[str] = set()
        for lane in db.list_lanes():
            if lane["bot_token"] in done:
                continue
            done.add(lane["bot_token"])
            try:
                await self.check_bot(lane["bot_token"])
            except telegram.TelegramError as exc:
                LOG.warning("lane %s: getWebhookInfo failed: %s", lane["slug"], exc)

    async def check_bot(self, bot_token: str) -> None:
        if messenger.is_messenger_token(bot_token) or meet.is_meet_token(bot_token):
            return
        receiver = self.receiver(bot_token)
        if receiver is None:  # send-only or disabled: the hub doesn't receive for it
            return
        lanes = db.bot_lanes(bot_token)
        mode = settings.resolved_delivery_mode()
        if mode == "webhook" and not settings.public_base_url:
            return  # misconfigured: sync_bot already warns that nothing is received
        info = await telegram.get_webhook_info(bot_token) or {}
        url = (info.get("url") or "").rstrip("/")
        expected = self.webhook_url(receiver["slug"]) if mode == "webhook" else ""
        if url == expected:
            if mode == "webhook" and self._secret_rejected(info):
                # Our address, someone else's secret: another copy of the hub
                # at this very address re-registered it. Re-register ours.
                LOG.warning("lanes %s: Telegram's deliveries are rejected (%s) — re-registering the webhook",
                            [lane["slug"] for lane in lanes], info.get("last_error_message"))
                await telegram.set_webhook(bot_token, expected, receiver["webhook_secret"])
            await self._delivery_restored(lanes)
            return
        if url and self.hub_lane_of(url, [lane["slug"] for lane in lanes]):
            # Ours, at a previous address or another lane of the bot: move it.
            await self.sync_bot(bot_token)
            return
        await self._delivery_lost(lanes, url)

    @staticmethod
    def _secret_rejected(info: dict) -> bool:
        """Telegram's last delivery failed with our 403 (bad secret token) recently."""
        recent = time.time() - 2 * max(settings.webhook_check_interval, 60)
        return (info.get("last_error_date") or 0) >= recent and "403" in (info.get("last_error_message") or "")

    async def _delivery_lost(self, lanes: list[dict], url: str) -> None:
        where = url or "nowhere: the webhook was deleted (something may be polling this bot)"
        now = int(time.time())
        text = (f"Telegram delivers this bot's updates to {where}, not to this hub — the lane receives "
                "nothing. Stop the other system (or revoke the bot's token in @BotFather), then press "
                "Take back on the lane card.")
        for lane in lanes:
            known = webhook_lost(lane["slug"])
            if known and known["url"] == url:
                continue  # already reported
            LOG.error("lane %s: %s", lane["slug"], text)
            db.set_lane_state(lane["slug"], "webhook_lost", json.dumps({"url": url, "since": now}))
            db.add_lane_log(lane["slug"], "error", text, now)
            await operator.notify(lane["slug"], f"⚠️ {text}")

    async def _delivery_restored(self, lanes: list[dict]) -> None:
        for lane in lanes:
            if webhook_lost(lane["slug"]):
                db.delete_lane_state(lane["slug"], "webhook_lost")
                text = "Telegram delivers this bot's updates to the hub again."
                db.add_lane_log(lane["slug"], "info", text, int(time.time()))
                await operator.notify(lane["slug"], f"✅ {text}")

    def _stop_poller(self, slug: str) -> None:
        task = self._pollers.pop(slug, None)
        if task:
            task.cancel()

    async def register_commands(self, lanes: list[dict]) -> None:
        """Show /autopilot_on_<bot> and /autopilot_off_<bot> in the command menu
        of each enabled hub-mode lane's bound chat. Best effort."""
        from .autopilot import bot_commands
        for lane in lanes:
            chat_id = (lane.get("default_chat_id") or "").strip()
            if not chat_id or not lane.get("enabled") or lane.get("receive_mode") == "send_only":
                continue
            try:
                await telegram.set_chat_commands(lane["bot_token"], chat_id, bot_commands(lane))
            except telegram.TelegramError as exc:
                LOG.warning("lane %s: setMyCommands failed: %s", lane["slug"], exc)
                if is_chat_gone_error(exc):
                    mark_chat_gone(lane["slug"], str(exc))

    async def _autopilot_loop(self) -> None:
        LOG.info("autopilot background loop started (interval=30s)")
        while True:
            try:
                await autopilot_check_pass()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("autopilot loop error: %s", exc)
            await asyncio.sleep(30)

    async def _poll_loop(self, slug: str) -> None:
        LOG.info("poller started for lane %s (interval=%.1fs)", slug, settings.poll_interval)
        while True:
            try:
                await self._poll_once(slug)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("lane %s: poll error: %s", slug, exc)
            await asyncio.sleep(settings.poll_interval)

    async def _poll_once(self, slug: str) -> None:
        lane = db.get_lane(slug)
        if not lane or not lane["enabled"] or lane.get("receive_mode") == "send_only":
            return
        offset_raw = db.get_lane_state(slug, "next_offset")
        offset = int(offset_raw) if offset_raw is not None else None
        updates = await telegram.get_updates(lane["bot_token"], offset)
        if not updates:
            return
        for upd in updates:
            if isinstance(upd.get("callback_query"), dict):
                await handle_callback_query(slug, upd["callback_query"])
                continue
            ingest_update(slug, upd)
            await handle_incoming_update_commands(slug, upd)
        db.set_lane_state(slug, "next_offset", str(updates[-1]["update_id"] + 1))
        LOG.info("lane %s: ingested %d updates", slug, len(updates))

    async def _stt_loop(self) -> None:
        LOG.info("STT background worker started")
        while True:
            try:
                processed = await self.stt_step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("STT worker loop error: %s", exc)
                processed = False
            if not processed:
                await asyncio.sleep(3)

    async def stt_step(self) -> bool:
        if not settings.stt_enabled:
            return False
        now = int(time.time())
        row = db.get_next_pending_transcript(now)
        if not row:
            return False
        fuid = row["file_unique_id"]
        lane_slug = row["lane_slug"]
        file_id = row["file_id"]
        attempts = row["attempts"]
        lane = db.get_lane(lane_slug)
        if not lane or not lane.get("enabled"):
            db.update_transcript_failed(fuid, attempts=attempts + 1, error="lane missing or disabled")
            return True
        try:
            if file_id.startswith(messenger.FILE_PREFIX):
                data = messenger.read_file(file_id)
                if data is None:
                    raise FileNotFoundError(f"messenger clip {file_id} is missing")
                media = json.loads((db.find_media_message(file_id) or {}).get("media") or "{}")
                filename, ctype = media.get("name") or file_id, media.get("mime") or "audio/mp4"
            else:
                info = await telegram.get_file(lane["bot_token"], file_id)
                file_path = info.get("file_path")
                if not file_path:
                    raise telegram.TelegramError("telegram returned no file_path")
                data, ctype = await telegram.download_file(lane["bot_token"], file_path)
                filename = file_path.rsplit("/", 1)[-1] if "/" in file_path else file_path
            from . import stt
            if stt.loudnorm_wanted(attempts):
                data, filename, ctype = await stt.loudnorm(data, filename, ctype)
            result = await stt.transcribe(data, filename, ctype)
            text = (result.get("text") or "").strip()
            language = result.get("language")
            duration = row.get("duration")
            if stt.is_suspicious_empty(text, duration):
                # A quiet recording can come back as "" — not a success. Retry
                # once (normalised, see HUB_STT_LOUDNORM), then mark it failed
                # so asking /transcribe again re-runs it.
                new_attempts = attempts + 1
                err = f"{stt.EMPTY_MARK}: STT returned no text for a {duration}s recording"
                LOG.warning("STT empty result for %s (attempt %d, %ss)", fuid, new_attempts, duration)
                if (row.get("error") or "").startswith(stt.EMPTY_MARK) or new_attempts >= 3:
                    db.update_transcript_failed(fuid, attempts=new_attempts, error=err)
                else:
                    db.update_transcript_retry(fuid, attempts=new_attempts, next_try_at=now + 30, error=err)
                return True
            db.update_transcript_done(fuid, text=text, language=language)
            return True
        except Exception as exc:
            new_attempts = attempts + 1
            short_err = str(exc)
            if lane.get("bot_token"):
                short_err = short_err.replace(lane["bot_token"], "<token>")
            if settings.stt_key:
                short_err = short_err.replace(settings.stt_key, "<key>")
            short_err = short_err[:500]
            LOG.warning("STT transcription error for %s (attempt %d): %s", fuid, new_attempts, short_err)
            if new_attempts >= 3:
                db.update_transcript_failed(fuid, attempts=new_attempts, error=short_err)
            else:
                backoff = 60 if new_attempts == 1 else (300 if new_attempts == 2 else 1800)
                db.update_transcript_retry(fuid, attempts=new_attempts, next_try_at=now + backoff, error=short_err)
            return True


def webhook_lost(slug: str) -> dict | None:
    """{url, since} while the watchdog sees the lane's bot delivering elsewhere."""
    raw = db.get_lane_state(slug, "webhook_lost")
    return json.loads(raw) if raw else None


_CHAT_GONE_PHRASES = (
    "group chat was deleted",
    "chat not found",
    "bot was kicked",
    "bot is not a member",
)


def is_chat_gone_error(exc: Exception | str) -> bool:
    """True when Telegram reports the lane's chat no longer exists or the bot
    was removed from it. Excludes network failures, 429s, and supergroup upgrades."""
    if isinstance(exc, telegram.TelegramError) and exc.payload.get("error_code") == 429:
        return False
    msg = str(exc).lower()
    if "telegram unreachable:" in msg or "too many requests" in msg or "429" in msg:
        return False
    if "upgraded to a supergroup" in msg:
        return False
    return any(phrase in msg for phrase in _CHAT_GONE_PHRASES)


def chat_gone(slug: str) -> dict | None:
    """{error, since} when Telegram reported the lane's bound chat is gone."""
    raw = db.get_lane_state(slug, "chat_gone")
    return json.loads(raw) if raw else None


def mark_chat_gone(slug: str, error: str) -> None:
    """Remember that Telegram says this lane's chat is gone; keep `since` on repeat."""
    known = chat_gone(slug)
    if known and known.get("error") == error:
        return
    since = known["since"] if known else int(time.time())
    db.set_lane_state(slug, "chat_gone", json.dumps({"error": error, "since": since}))


def clear_chat_gone(slug: str) -> None:
    """Clear the chat_gone flag once the chat responds again."""
    if chat_gone(slug) is not None:
        db.delete_lane_state(slug, "chat_gone")


runtime = LaneRuntime()
stt_step = runtime.stt_step
