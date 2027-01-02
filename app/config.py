"""LaneHub configuration — everything comes from environment variables.

The settings object is a plain mutable dataclass instance so tests can swap
individual fields without re-importing modules.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

VERSION = "0.21.0"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass
class Settings:
    # SQLite file. Everything LaneHub knows lives here (lanes, keys, history).
    db_path: Path = field(default_factory=lambda: Path(_env("HUB_DB_PATH", "./data/hub.db")))

    # Password for the /admin web UI. Empty = admin UI is locked out entirely.
    admin_password: str = field(default_factory=lambda: _env("HUB_ADMIN_PASSWORD"))

    # Public HTTPS origin of this hub, e.g. https://hub.example.com.
    # Required for webhook mode (Telegram must be able to reach it).
    public_base_url: str = field(default_factory=lambda: _env("HUB_PUBLIC_BASE_URL").rstrip("/"))

    # Earlier public origins of THIS hub (comma-separated), e.g. after a domain
    # move. A webhook Telegram still sends to one of them counts as the hub's
    # own and is moved to the current address. Any other URL — even one with
    # the same /{slug}/webhook path — belongs to another system: a second hub
    # holding the same bot token must never be mistaken for this one.
    previous_base_urls: tuple[str, ...] = field(default_factory=lambda: tuple(
        u.strip().rstrip("/") for u in _env("HUB_PREVIOUS_BASE_URLS").split(",") if u.strip()
    ))

    # How often (seconds) the hub asks Telegram where each bot's updates go,
    # to notice another system taking the webhook. 0 = never.
    webhook_check_interval: float = field(
        default_factory=lambda: float(_env("HUB_WEBHOOK_CHECK_INTERVAL", "300"))
    )

    # An @mention older than this many hours does not wake the agent (the
    # watcher was off, the chat moved on); the owner is told instead. 0 = no limit.
    wake_max_age_hours: float = field(default_factory=lambda: float(_env("HUB_WAKE_MAX_AGE_HOURS", "24")))

    # Interactive API docs (/docs, /redoc, /openapi.json). Off by default: they
    # list every route of the hub to anyone who asks. docs/API.md is the reference.
    api_docs: bool = field(
        default_factory=lambda: _env("HUB_API_DOCS").lower() in ("1", "true")
    )

    # webhook | polling | off. Default: webhook when public_base_url is set,
    # polling otherwise. "off" disables Telegram delivery (used in tests).
    delivery_mode: str = field(default_factory=lambda: _env("HUB_DELIVERY_MODE"))

    # Pause between getUpdates long-poll rounds (polling mode).
    poll_interval: float = field(default_factory=lambda: float(_env("HUB_POLL_INTERVAL", "2")))

    # Telegram Bot API origin — overridable for tests / local fake server.
    telegram_api: str = field(
        default_factory=lambda: _env("HUB_TELEGRAM_API", "https://api.telegram.org").rstrip("/")
    )

    # Boards module feature flag (HUB_BOARDS="1" or "true").
    boards_enabled: bool = field(
        default_factory=lambda: _env("HUB_BOARDS").lower() in ("1", "true")
    )

    # Dev cards module feature flag (HUB_CARDS="1" or "true").
    cards_enabled: bool = field(
        default_factory=lambda: _env("HUB_CARDS").lower() in ("1", "true")
    )

    # Meet lanes: live Google Meet captions read by the browser extension
    # (HUB_MEET="1" or "true"; app/meet.py). Call lines older than
    # HUB_MEET_KEEP_DAYS are deleted (0 = keep all).
    meet_enabled: bool = field(
        default_factory=lambda: _env("HUB_MEET").lower() in ("1", "true")
    )
    meet_keep_days: int = field(default_factory=lambda: int(_env("HUB_MEET_KEEP_DAYS", "30") or 30))

    # MCP server for agents at /{lane}/mcp (the main way to connect an agent).
    # On unless HUB_MCP is "0", "false" or "off".
    mcp_enabled: bool = field(
        default_factory=lambda: _env("HUB_MCP", "1").lower() not in ("0", "false", "off", "no")
    )

    # Speech-to-text endpoint (multipart POST, field `file`, JSON reply with
    # `text`), e.g. https://api.openai.com/v1/audio/transcriptions or a
    # self-hosted Whisper server. Empty = voice messages are not transcribed.
    stt_url: str = field(default_factory=lambda: _env("HUB_STT_URL"))

    # Optional API key, sent as `Authorization: Bearer <key>`.
    stt_key: str = field(default_factory=lambda: _env("HUB_STT_KEY"))

    # Header that carries the key. `Authorization` (default) sends it as a
    # Bearer token; any other name (e.g. X-API-Key) sends the bare key.
    stt_key_header: str = field(default_factory=lambda: _env("HUB_STT_KEY_HEADER", "Authorization"))

    # Optional `model` form field (OpenAI needs one, e.g. whisper-1).
    stt_model: str = field(default_factory=lambda: _env("HUB_STT_MODEL"))

    # Optional language hint for transcription (form field `language`). Empty = auto.
    stt_language: str = field(default_factory=lambda: _env("HUB_STT_LANGUAGE"))

    # Maximum media duration in seconds for automatic transcription (longer is skipped).
    stt_max_seconds: int = field(default_factory=lambda: int(_env("HUB_STT_MAX_SECONDS", "900")))

    # Request timeout in seconds for transcription calls.
    stt_timeout: float = field(default_factory=lambda: float(_env("HUB_STT_TIMEOUT", "600")))

    # Loudness normalisation (ffmpeg `loudnorm`) before audio goes to STT, for
    # quiet recordings that come back as empty text. `retry` (default) touches
    # only repeat attempts, so a first pass sends the file unchanged; `always`
    # normalises every file; `off` never. Without ffmpeg on PATH, or if ffmpeg
    # fails, the original file is sent.
    stt_loudnorm: str = field(default_factory=lambda: _env("HUB_STT_LOUDNORM", "retry").lower())

    # An empty transcript of a recording longer than this many seconds is not
    # a success: it is retried once, then marked `failed` (retryable via
    # POST /{lane}/transcribe/{file_id}).
    stt_empty_min_seconds: int = field(default_factory=lambda: int(_env("HUB_STT_EMPTY_MIN_SECONDS", "2")))

    @property
    def stt_enabled(self) -> bool:
        return bool(self.stt_url)

    def resolved_delivery_mode(self) -> str:
        if self.delivery_mode in ("webhook", "polling", "off"):
            return self.delivery_mode
        return "webhook" if self.public_base_url else "polling"


settings = Settings()
