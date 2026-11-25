"""Operator API for dev cards (panel session). Reads everything, frees or
cancels a card, manages keys. It writes no text a worker will act on: those
are signed on the author's computer, and the hub has no signing secret."""
from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..routes_admin import require_admin
from . import keys, store
from .routes_agent import Reason, listing, respond

router = APIRouter(prefix="/admin/api/cards", dependencies=[Depends(require_admin)])


class KeyCreate(BaseModel):
    label: str
    role: str


@router.get("")
def admin_cards(status: str | None = None, project: str | None = None) -> Any:
    return listing(status, project)


# Before /{card_id}, or "keys" would be taken for a card id.
@router.get("/keys")
def admin_keys() -> dict:
    return {"keys": keys.list_keys()}


@router.post("/keys", status_code=201)
def admin_key_create(req: KeyCreate) -> dict:
    """The only answer that ever carries the key's value."""
    try:
        key, raw = keys.create(req.label, req.role)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {**key, "key": raw}


@router.post("/keys/{key_id}/revoke")
def admin_key_revoke(key_id: int) -> dict:
    try:
        return keys.revoke(key_id)
    except store.NotFound:
        raise HTTPException(status_code=404, detail="key not found")


@router.get("/{card_id}")
def admin_card(card_id: str) -> Any:
    return respond(lambda: {**store.get_card(card_id), "serverNow": int(time.time())})


@router.post("/{card_id}/release")
def admin_release(card_id: str, req: Reason) -> Any:
    return respond(lambda: store.release(card_id, "admin", req.reason))


@router.post("/{card_id}/cancel")
def admin_cancel(card_id: str, req: Reason) -> Any:
    return respond(lambda: store.cancel(card_id, "admin", req.reason))
