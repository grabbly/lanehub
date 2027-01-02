"""Speech-to-text client for LaneHub.

One multipart POST to `HUB_STT_URL` with the audio as `file`; the JSON reply
must carry `text`. That is the shape of OpenAI's /v1/audio/transcriptions and
of most self-hosted Whisper servers, so either works: the key goes as
`Authorization: Bearer`, `model` and `language` are sent only when set.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from typing import Any

import httpx

from .config import settings

LOG = logging.getLogger("lanehub.stt")


class SttError(Exception):
    """Raised when STT fails or returns an unexpected response."""
    pass


def _redact_key(text: str) -> str:
    if settings.stt_key:
        return text.replace(settings.stt_key, "<key>")
    return text


async def transcribe(data: bytes, filename: str, mime: str | None) -> dict[str, Any]:
    """Transcribe audio bytes using the configured STT service.

    POSTs multipart form with field `file` and optional `language` to settings.stt_url.
    Returns parsed JSON containing at least `text`.
    Raises SttError on non-2xx response, invalid JSON, missing text, or network failure.
    """
    if not settings.stt_url:
        raise SttError("STT service is not configured (HUB_STT_URL is empty)")

    headers = {}
    if settings.stt_key:
        name = settings.stt_key_header or "Authorization"
        if name.lower() == "authorization":
            headers["Authorization"] = f"Bearer {settings.stt_key}"
        else:
            headers[name] = settings.stt_key

    files = {"file": (filename or "audio.ogg", data, mime or "audio/ogg")}
    form_data: dict[str, str] = {}
    if settings.stt_model:
        form_data["model"] = settings.stt_model
    if settings.stt_language:
        form_data["language"] = settings.stt_language

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                settings.stt_url,
                files=files,
                data=form_data if form_data else None,
                headers=headers,
                timeout=settings.stt_timeout,
            )
    except Exception as exc:
        raise SttError(f"STT request failed: {_redact_key(str(exc))}") from exc

    if not resp.is_success:
        raise SttError(f"STT returned HTTP {resp.status_code}: {_redact_key(resp.text[:200])}")

    try:
        res = resp.json()
    except Exception as exc:
        raise SttError("STT returned invalid JSON") from exc

    if not isinstance(res, dict) or "text" not in res or not isinstance(res["text"], str):
        raise SttError("STT response missing 'text' string")

    return res


# Error text kept on a row whose STT reply was empty, so the worker can tell
# "already retried once" from a first empty result.
EMPTY_MARK = "empty transcript"


# Containers ffmpeg may open: the files come from chat members, and playlist
# formats (HLS, concat) would let one pull in other files or addresses.
FFMPEG_INPUTS = "ogg,mp3,aac,flac,wav,caf,amr,mov,mp4,m4a,3gp,3g2,mj2,matroska,webm"


def is_suspicious_empty(text: str | None, duration: int | None) -> bool:
    """True when an empty transcript can't be right: the recording is long
    enough to hold speech. Unknown duration is taken at face value."""
    if (text or "").strip():
        return False
    return duration is not None and duration > settings.stt_empty_min_seconds


def loudnorm_wanted(attempt: int) -> bool:
    mode = settings.stt_loudnorm
    if mode in ("always", "1", "on", "true", "yes"):
        return True
    if mode == "retry":
        return attempt > 0
    return False


async def loudnorm(data: bytes, filename: str, mime: str | None) -> tuple[bytes, str, str | None]:
    """Normalise loudness with ffmpeg and re-encode as Ogg/Opus.

    Returns (data, filename, mime). Gives back the input unchanged when ffmpeg
    is not installed or fails, so normalising can never lose a transcript.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        LOG.info("loudnorm skipped: ffmpeg not found")
        return data, filename, mime
    with tempfile.TemporaryDirectory(prefix="lanehub-stt-") as tmp:
        src = os.path.join(tmp, "in")
        dst = os.path.join(tmp, "out.ogg")
        with open(src, "wb") as fh:
            fh.write(data)
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-protocol_whitelist", "file", "-format_whitelist", FFMPEG_INPUTS,
                "-i", src, "-vn", "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "48k", dst,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, err = await asyncio.wait_for(proc.communicate(), timeout=120)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                LOG.warning("loudnorm timed out; sending the original file")
                return data, filename, mime
        except Exception as exc:
            LOG.warning("loudnorm could not run ffmpeg: %s", exc)
            return data, filename, mime
        if proc.returncode != 0 or not os.path.exists(dst) or os.path.getsize(dst) == 0:
            LOG.warning("loudnorm failed (exit %s): %s", proc.returncode, (err or b"").decode(errors="replace")[:200])
            return data, filename, mime
        with open(dst, "rb") as fh:
            out = fh.read()
    base = (filename or "audio").rsplit(".", 1)[0]
    return out, f"{base}.ogg", "audio/ogg"
