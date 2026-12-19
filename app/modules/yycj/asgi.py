"""Single-process ASGI gateway for Shanxiu (Flask) and the embedded YYCJ module.

Shanxiu remains the only Telegram update consumer. YYCJ's FastAPI app owns only
its HTTP API/static Mini App and async business services; its aiogram Dispatcher
receives selected updates forwarded by the PTB bridge.
"""
from __future__ import annotations

import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from sqlalchemy.engine import make_url
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from a2wsgi import WSGIMiddleware

logger = logging.getLogger(__name__)
_RUNTIME_DIR = Path(__file__).resolve().parent / "runtime"


def _postgres_url(flask_app: Any) -> str | None:
    """Return the Flask app's PostgreSQL URL as a driver-neutral URL."""
    raw = (flask_app.config.get("SQLALCHEMY_DATABASE_URI") or os.getenv("DATABASE_URL") or "").strip()
    if not raw:
        return None
    try:
        url = make_url(raw)
    except Exception:
        return None
    if url.get_backend_name() != "postgresql":
        return None
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


def _https_base(value: str) -> str:
    value = value.strip().rstrip("/")
    if value and "://" not in value:
        value = "https://" + value
    return value


def _prepare_runtime(flask_app: Any) -> bool:
    """Enable YYCJ only when it can use the exact same PostgreSQL database."""
    if os.getenv("YYCJ_ENABLED", "1").strip().lower() in {"0", "false", "no", "off"}:
        os.environ["YYCJ_ENABLED"] = "0"
        return False

    database_url = _postgres_url(flask_app)
    if not database_url:
        os.environ["YYCJ_ENABLED"] = "0"
        logger.warning("YYCJ module disabled: configure Shanxiu DATABASE_URL as PostgreSQL to share one database")
        return False

    # Keep Shanxiu's psycopg2 URL intact in Flask; YYCJ normalizes this shared
    # driver-neutral URL to postgresql+asyncpg in its own Settings object.
    os.environ["DATABASE_URL"] = database_url
    main_token = (os.getenv("TG_BOT_TOKEN") or "").strip()
    # Never let the copied YYCJ project select a second Telegram identity.
    os.environ["BOT_TOKEN"] = main_token
    os.environ["WEBHOOK_HOST"] = ""
    os.environ["YYCJ_EMBEDDED"] = "1"

    # YYCJ super-admins may be named explicitly. If omitted, only Shanxiu's
    # global ADMIN_ID is inherited; group and clone admins are not promoted.
    admin_ids = (
        os.getenv("YYCJ_ADMIN_IDS")
        or os.getenv("ADMIN_IDS")
        or os.getenv("ADMIN_ID")
        or ""
    )
    os.environ["ADMIN_IDS"] = admin_ids

    webapp_url = (os.getenv("WEBAPP_URL") or "").strip()
    if not webapp_url:
        webapp_url = _https_base(os.getenv("PUBLIC_BASE_URL") or os.getenv("RAILWAY_PUBLIC_DOMAIN") or "")
    if webapp_url:
        parsed = urlparse(_https_base(webapp_url))
        os.environ["WEBAPP_URL"] = urlunparse((parsed.scheme, parsed.netloc, "/app/", "", "", ""))

    if str(_RUNTIME_DIR) not in sys.path:
        sys.path.insert(0, str(_RUNTIME_DIR))

    os.environ["YYCJ_ENABLED"] = "1"
    return True


def _yycj_http_path(path: str) -> bool:
    return (
        path == "/api" or path.startswith("/api/")
        or path == "/app" or path.startswith("/app/")
        or path == "/health"
    )


class IntegratedASGI:
    """Route YYCJ HTTP paths to FastAPI and all legacy paths to Flask."""

    def __init__(self, flask_app: Any, yycj_app: Any | None):
        self._flask_app = flask_app
        self.flask_asgi = WSGIMiddleware(flask_app)
        self.yycj_app = yycj_app
        self.lifespan_app = Starlette(lifespan=self._lifespan)

    @asynccontextmanager
    async def _lifespan(self, _app):
        from app.modules.core.routes import run_bot

        if self.yycj_app is not None:
            async with self.yycj_app.router.lifespan_context(self.yycj_app):
                await run_bot(self._flask_app)
                try:
                    yield
                finally:
                    await self._stop_shanxiu_bots()
        else:
            await run_bot(self._flask_app)
            try:
                yield
            finally:
                await self._stop_shanxiu_bots()

    async def _stop_shanxiu_bots(self) -> None:
        try:
            from app import bot_clone_manager
            await bot_clone_manager.stop_all_clones()
        except Exception:
            logger.exception("Could not stop all Shanxiu clone bots cleanly")

        try:
            from app.modules.core import routes as core_routes
            application = core_routes.global_ptb_app
            if application is None:
                return
            updater = application.updater
            if updater is not None and updater.running:
                await updater.stop()
            if application.running:
                await application.stop()
            await application.shutdown()
        except Exception:
            logger.exception("Could not stop the Shanxiu main Bot cleanly")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.lifespan_app(scope, receive, send)
            return
        if scope["type"] != "http":
            await JSONResponse({"detail": "Unsupported protocol"}, status_code=404)(scope, receive, send)
            return

        path = scope.get("path", "/")
        if path == "/webhook" or path.startswith("/webhook/"):
            # YYCJ must never own a second Telegram webhook endpoint.
            await JSONResponse({"detail": "YYCJ Bot webhook is disabled; use /core/webhook"}, status_code=404)(scope, receive, send)
            return

        if _yycj_http_path(path):
            if self.yycj_app is None:
                await JSONResponse(
                    {"detail": "YYCJ requires the shared PostgreSQL DATABASE_URL"},
                    status_code=503,
                )(scope, receive, send)
            else:
                await self.yycj_app(scope, receive, send)
            return

        await self.flask_asgi(scope, receive, send)


def create_integrated_app(flask_app: Any):
    """Build the single ASGI service used by ``python run.py``."""
    enabled = _prepare_runtime(flask_app)
    yycj_app = None
    if enabled:
        # Environment is prepared before importing the copied runtime so its
        # cached Settings and module-level Bot use the Shanxiu token/database.
        from bot.config import get_settings
        get_settings.cache_clear()
        from bot.main import app as yycj_app, bot as yycj_bot
        main_token = (os.getenv("TG_BOT_TOKEN") or "").strip()
        if main_token and getattr(yycj_bot, "token", None) != main_token:
            raise RuntimeError("YYCJ and Shanxiu must use the same main Telegram Bot token")

    return IntegratedASGI(flask_app, yycj_app)
