"""LaneHub — self-hosted Telegram bridge hub.

App wiring: fixed routes (health/version/admin) are registered BEFORE the
dynamic /{lane}/... bridge router so they can never be shadowed by a lane
slug; reserved slugs are additionally rejected at lane creation.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Cookie, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from . import db
from .config import VERSION, settings
from .routes_admin import router as admin_router
from .routes_auth import is_authenticated
from .routes_auth import router as auth_router
from .routes_bridge import router as bridge_router
from .runtime import runtime

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
# httpx logs every request URL at INFO, and Bot API URLs carry the bot token
# (https://api.telegram.org/bot<TOKEN>/...) — keep it out of `docker logs`.
logging.getLogger("httpx").setLevel(logging.WARNING)

STATIC_DIR = Path(__file__).parent / "static"
SCRIPTS_DIR = Path(__file__).parent.parent / "scripts"
WATCHER_FILE = SCRIPTS_DIR / "telegram_watch.py"

# The panel shows every lane key: it runs only its own code, talks only to its
# own hub and can't be framed.
PANEL_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

# Helper scripts served from the hub so an agent gets the exact versions that
# match this hub (the recipe curls them into the project dir).
HELPERS = {
    "tg-fetch.sh": "read the team chat",
    "tg-report.sh": "post to the team chat",
    "tg-file.sh": "download a photo/file someone posted in the chat",
    "tg-send-file.sh": "send a file (screenshot, report, log) to the team chat",
    "ask-operator.sh": "ask the operator a clarifying question",
    "tg-autopilot.sh": "control autopilot mode (on/off/status)",
    "tg-secret.sh": "hand a key/password to another lane once, without posting it",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.connect().close()  # create schema up front
    if settings.boards_enabled:
        from .boards import store as boards_store

        boards_store.recover_moved_boards()
    await runtime.sync_all()
    runtime.start_watchdog()
    runtime.start_stt_worker()
    try:
        yield
    finally:
        await runtime.stop_all()


def create_app() -> FastAPI:
    docs = {} if settings.api_docs else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    app = FastAPI(title="LaneHub", version=VERSION, lifespan=lifespan, **docs)

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/version")
    async def version() -> dict:
        return {"name": "LaneHub", "version": VERSION, "deliveryMode": settings.resolved_delivery_mode()}

    @app.get("/", include_in_schema=False)
    async def root(hub_session: str | None = Cookie(default=None)) -> HTMLResponse:
        """The single web UI. The sign-in state is stamped into the page so the
        login form is part of the first paint: Safari only offers a saved
        password for a field that is visible when the page loads."""
        html = (STATIC_DIR / "app.html").read_text(encoding="utf-8")
        auth = "1" if is_authenticated(hub_session) else "0"
        html = html.replace('<html lang="en">', f'<html lang="en" data-auth="{auth}">', 1)
        return HTMLResponse(html, headers=PANEL_HEADERS)

    # Old /admin entrance still redirects to the unified page (docs, bookmarks).
    @app.get("/admin", include_in_schema=False)
    async def admin_ui() -> RedirectResponse:
        return RedirectResponse(url="/", status_code=307)

    @app.get("/watcher.py", include_in_schema=False)
    async def watcher_script() -> FileResponse:
        """The @mention watcher, served straight from the hub so onboarding can
        `curl {hub}/watcher.py` and always get the version matching this hub."""
        return FileResponse(WATCHER_FILE, media_type="text/x-python", filename="telegram_watch.py")

    @app.get("/{name}.sh", include_in_schema=False)
    async def helper_script(name: str) -> FileResponse:
        """Serve a lane helper (tg-fetch / tg-report / ask-operator) so onboarding
        can `curl {hub}/tg-report.sh` and get the version matching this hub."""
        fname = f"{name}.sh"
        if fname not in HELPERS:
            raise HTTPException(status_code=404, detail="unknown helper")
        return FileResponse(SCRIPTS_DIR / fname, media_type="text/x-shellscript", filename=fname)

    app.include_router(auth_router)
    app.include_router(admin_router)
    if settings.boards_enabled:
        from .boards.routes_admin import router as boards_admin_router
        from .boards.routes_agent import router as boards_agent_router
        from .boards.routes_client import router as boards_client_router

        app.include_router(boards_admin_router)
        app.include_router(boards_client_router)
        app.include_router(boards_agent_router)
    if settings.cards_enabled:
        from .cards.routes_admin import router as cards_admin_router
        from .cards.routes_agent import router as cards_agent_router

        app.include_router(cards_admin_router)
        app.include_router(cards_agent_router)
    if settings.meet_enabled:
        from .meet import router as meet_router

        app.include_router(meet_router)
    if settings.mcp_enabled:
        from .mcp import router as mcp_router

        app.include_router(mcp_router)
    app.include_router(bridge_router)
    return app


app = create_app()
