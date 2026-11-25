"""Cards API for agents: /api/cards, authenticated by X-Cards-Key.

    author  writes cards, publishes them, answers questions, reviews
    worker  takes cards, reports progress, asks, submits

The worker role can't publish or approve. Nothing here wakes or starts anyone.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import keys, store

router = APIRouter(prefix="/api/cards")


def _key(x_cards_key: str = Header(default="")) -> dict:
    key = keys.find(x_cards_key.strip())
    if not key:
        raise HTTPException(status_code=401, detail="invalid cards key")
    return key


def _role(role: str) -> Callable[..., str]:
    """Dependency: the actor name of a key that has this role."""
    def check(key: dict = Depends(_key)) -> str:
        if key["role"] != role:
            raise HTTPException(status_code=403, detail=f"this needs a key with the '{role}' role")
        return f"{key['role']}:{key['label']}"
    return check


_author, _worker = _role("author"), _role("worker")


def respond(call: Callable[[], Any]) -> Any:
    """Run a store call and turn its refusals into HTTP answers."""
    try:
        return call()
    except store.NotFound:
        raise HTTPException(status_code=404, detail="card not found")
    except store.Conflict as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc), "card": exc.card})
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


def parse_statuses(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return store.OPEN_STATUSES
    if raw == "all":
        return store.STATUSES
    return tuple(s.strip() for s in raw.split(",") if s.strip())


def listing(status: str | None, project: str | None) -> Any:
    return respond(lambda: {"cards": store.list_cards(parse_statuses(status), project),
                            "serverNow": int(time.time())})


class _Body(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class CardCreate(_Body):
    id: str
    project: str
    title: str
    repo: str
    base: str
    branch: str
    priority: str = "normal"
    task: str = ""
    context: str = ""
    allowed: str = ""
    forbidden: str = ""
    checks: str = ""


class CardEdit(_Body):
    version: int
    title: str | None = None
    repo: str | None = None
    base: str | None = None
    branch: str | None = None
    priority: str | None = None
    task: str | None = None
    context: str | None = None
    allowed: str | None = None
    forbidden: str | None = None
    checks: str | None = None


class Publish(_Body):
    version: int
    signature: str


class Claim(_Body):
    worker: str


class Progress(Claim):
    progress: int = Field(strict=True)
    eta_min: int = Field(alias="etaMin", strict=True)
    now: str


class Block(Claim):
    question: str


class Submit(Claim):
    report: str
    commits: list[str] = Field(default_factory=list, max_length=200)


class Answer(_Body):
    text: str
    signature: str


class Review(_Body):
    version: int
    decision: Literal["approve", "rework"]
    text: str
    signature: str = ""


class Reason(_Body):
    reason: str


@router.get("")
def cards_list(status: str | None = None, project: str | None = None, _: dict = Depends(_key)) -> Any:
    return listing(status, project)


# Before /{card_id}, or "events" would be taken for a card id.
@router.get("/events")
def cards_events(since: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=500),
                 project: str | None = None, _: dict = Depends(_key)) -> dict:
    rows = store.list_events(since, limit, project)
    return {"events": rows, "nextCursor": rows[-1]["id"] if rows else since, "serverNow": int(time.time())}


@router.get("/{card_id}")
def cards_get(card_id: str, _: dict = Depends(_key)) -> Any:
    return respond(lambda: {**store.get_card(card_id), "serverNow": int(time.time())})


@router.post("", status_code=201)
def cards_create(req: CardCreate, actor: str = Depends(_author)) -> Any:
    fields = req.model_dump()
    return respond(lambda: store.create_card(fields.pop("id"), fields.pop("project"), actor, **fields))


@router.patch("/{card_id}")
def cards_edit(card_id: str, req: CardEdit, actor: str = Depends(_author)) -> Any:
    fields = {k: v for k, v in req.model_dump(exclude_unset=True).items() if v is not None}
    return respond(lambda: store.edit_card(card_id, actor, fields.pop("version"), **fields))


@router.post("/{card_id}/publish")
def cards_publish(card_id: str, req: Publish, actor: str = Depends(_author)) -> Any:
    return respond(lambda: store.publish(card_id, actor, req.version, req.signature))


@router.post("/{card_id}/withdraw")
def cards_withdraw(card_id: str, actor: str = Depends(_author)) -> Any:
    return respond(lambda: store.withdraw(card_id, actor))


@router.post("/{card_id}/claim")
def cards_claim(card_id: str, req: Claim, actor: str = Depends(_worker)) -> Any:
    return respond(lambda: store.claim(card_id, actor, req.worker))


@router.post("/{card_id}/progress")
def cards_progress(card_id: str, req: Progress, actor: str = Depends(_worker)) -> Any:
    return respond(lambda: store.set_progress(card_id, actor, req.worker, req.progress, req.eta_min, req.now))


@router.post("/{card_id}/block")
def cards_block(card_id: str, req: Block, actor: str = Depends(_worker)) -> Any:
    return respond(lambda: store.block(card_id, actor, req.worker, req.question))


@router.post("/{card_id}/submit")
def cards_submit(card_id: str, req: Submit, actor: str = Depends(_worker)) -> Any:
    return respond(lambda: store.submit(card_id, actor, req.worker, req.report, req.commits))


@router.post("/{card_id}/answer")
def cards_answer(card_id: str, req: Answer, actor: str = Depends(_author)) -> Any:
    return respond(lambda: store.answer(card_id, actor, req.text, req.signature))


@router.post("/{card_id}/review")
def cards_review(card_id: str, req: Review, actor: str = Depends(_author)) -> Any:
    return respond(lambda: store.review(card_id, actor, req.version, req.decision, req.text, req.signature))


@router.post("/{card_id}/release")
def cards_release(card_id: str, req: Reason, actor: str = Depends(_author)) -> Any:
    return respond(lambda: store.release(card_id, actor, req.reason))


@router.post("/{card_id}/cancel")
def cards_cancel(card_id: str, req: Reason, actor: str = Depends(_author)) -> Any:
    return respond(lambda: store.cancel(card_id, actor, req.reason))
