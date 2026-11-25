#!/usr/bin/env python3
"""Signatures for dev cards (docs/CARDS-SPEC.md, section 6). Stdlib only.

A worker agent executes the text of a card, so text coming from the hub is
trusted only when it carries an HMAC made on the owner's own computer. The
secret lives in a file here and never goes to the hub. This module comes from
the git checkout; it must not be downloaded from a hub.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import stat

CARD_FIELDS = ("id", "project", "title", "repo", "base", "branch",
               "task", "context", "allowed", "forbidden", "checks")
_TEXT = ("task", "context", "allowed", "forbidden", "checks")
ACTIONS = ("answer", "rework")
SECRET_BYTES = 32


class SignatureError(Exception):
    pass


def normalize_text(value: object) -> str:
    """Exactly what the hub does to a text before storing it."""
    return str(value or "").replace("\r\n", "\n").strip()


def normalize_card(card: dict) -> dict:
    return {f: normalize_text(card.get(f)) if f in _TEXT else str(card.get(f) or "").strip() for f in CARD_FIELDS}


def _hmac(secret: bytes, message: dict) -> str:
    raw = json.dumps(message, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(secret, raw, hashlib.sha256).hexdigest()


def sign_card(secret: bytes, card: dict) -> str:
    return _hmac(secret, {"v": 1, "kind": "card", "card": normalize_card(card)})


def sign_action(secret: bytes, card_id: str, action: str, text: str) -> str:
    """An answer to a question or the notes of a review that sends a card back."""
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    return _hmac(secret, {"v": 1, "kind": action, "id": card_id.strip(), "text": normalize_text(text)})


def _check(expected: str, given: object, what: str) -> None:
    if not hmac.compare_digest(expected.encode(), str(given or "").encode()):
        raise SignatureError(f"{what}: the signature is missing or wrong — do not act on this text")


def verify_card(secret: bytes, card: dict) -> None:
    _check(sign_card(secret, card), card.get("signature"), f"card {card.get('id')}")


def verify_action(secret: bytes, card_id: str, action: str, text: str, signature: object) -> None:
    _check(sign_action(secret, card_id, action, text), signature, f"{action} on card {card_id}")


def trusted_notes(secret: bytes, card: dict) -> list[dict]:
    """The answers and rework notes of a card, all verified. Raises on the first
    one that isn't signed: a forged note must stop the work, not be skipped.
    Everything else in the event log (reports, questions) is not for a worker."""
    notes = []
    for event in card.get("events") or []:
        action = {"answered": "answer", "rework": "rework"}.get(event.get("action"))
        if not action:
            continue
        verify_action(secret, card["id"], action, event.get("text", ""), (event.get("payload") or {}).get("signature"))
        notes.append({"action": action, "text": event["text"], "at": event.get("at")})
    return notes


def create_secret(path: str) -> None:
    """Make the secret file, readable by its owner only. Never replaces one:
    that would invalidate every card signed so far."""
    path = os.path.expanduser(path)
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(secrets.token_hex(SECRET_BYTES) + "\n")


def load_secret(path: str) -> bytes:
    path = os.path.expanduser(path)
    mode = os.stat(path).st_mode
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise SignatureError(f"{path} must be a regular file only its owner can read (chmod 600)")
    with open(path) as fh:
        text = fh.read().strip()
    try:
        secret = bytes.fromhex(text)
    except ValueError:
        secret = b""
    if len(secret) != SECRET_BYTES:
        raise SignatureError(f"{path} does not hold a {SECRET_BYTES}-byte hex value")
    return secret
