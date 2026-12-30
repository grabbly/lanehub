"""Login for the single-operator web UI.

One form, one cookie (`hub_session`), one role: the operator signs in with
`HUB_ADMIN_PASSWORD`. The token machinery (sign/verify, secret, TTL) is shared
with the rest of the app via routes_admin; this module only checks the password
and issues the cookie. Data endpoints live under /admin/api/* and authenticate
via the same `hub_session` cookie.
"""
from __future__ import annotations

import asyncio
import secrets as pysecrets
import time

from fastapi import APIRouter, Cookie, HTTPException, Request, Response
from pydantic import BaseModel

from .config import VERSION, settings
from .routes_admin import SESSION_COOKIE, SESSION_TTL, sign_token, token_subject


def is_authenticated(token: str | None) -> bool:
    """Whether a session cookie carries the operator subject."""
    return token_subject(token) == "admin"


router = APIRouter(prefix="/api")

# Wrong passwords per client address: this many within the window, then 429
# until the oldest one is out of it. In memory, a restart forgets them.
LOGIN_FAILS_MAX = 10
LOGIN_WINDOW = 15 * 60
_login_fails: dict[str, list[float]] = {}


def _client_address(request: Request) -> str:
    """The visitor's address: the last X-Forwarded-For entry is the one the
    proxy in front of the hub wrote itself (earlier ones come from the client)."""
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
    return forwarded or (request.client.host if request.client else "")


def _recent_fails(address: str, now: float) -> list[float]:
    for key in [k for k, times in _login_fails.items() if times[-1] <= now - LOGIN_WINDOW]:
        del _login_fails[key]
    return [t for t in _login_fails.get(address, []) if t > now - LOGIN_WINDOW]


def _is_https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[-1].strip()
    return (proto or request.url.scheme) == "https"


class LoginRequest(BaseModel):
    # `email` is accepted for backward-compatible request bodies but ignored —
    # the single operator signs in with the password only.
    email: str = ""
    password: str


@router.post("/login")
async def login(req: LoginRequest, request: Request, response: Response) -> dict:
    if not settings.admin_password:
        raise HTTPException(status_code=503, detail="HUB_ADMIN_PASSWORD is not set — the hub is locked")
    address, now = _client_address(request), time.time()
    fails = _recent_fails(address, now)
    if len(fails) >= LOGIN_FAILS_MAX:
        wait = int(fails[0] + LOGIN_WINDOW - now) + 1
        raise HTTPException(status_code=429, detail="too many wrong passwords, try again later",
                            headers={"Retry-After": str(wait)})
    if not pysecrets.compare_digest(req.password.encode(), settings.admin_password.encode()):
        # counted before the pause, so parallel guesses can't slip past the limit
        _login_fails[address] = [*fails, now]
        await asyncio.sleep(1)  # slow down brute force
        raise HTTPException(status_code=401, detail="wrong password")
    _login_fails.pop(address, None)
    token = sign_token("admin", int(time.time()) + SESSION_TTL)
    response.set_cookie(
        SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="lax", path="/",
        secure=_is_https(request),
    )
    return {"ok": True}


@router.post("/logout")
async def logout(response: Response) -> dict:
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/session")
async def session(hub_session: str | None = Cookie(default=None)) -> dict:
    """Unauthenticated probe: whether an operator session is active."""
    return {
        "version": VERSION,
        "authenticated": is_authenticated(hub_session),
        "deliveryMode": settings.resolved_delivery_mode(),
        "publicBaseUrl": settings.public_base_url or None,
        "adminPasswordSet": bool(settings.admin_password),
        "boardsEnabled": settings.boards_enabled,
        "cardsEnabled": settings.cards_enabled,
        "mcpEnabled": settings.mcp_enabled,
        "meetEnabled": settings.meet_enabled,
        "sttEnabled": settings.stt_enabled,
    }
