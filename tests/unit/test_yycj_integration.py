import os
import sys
from pathlib import Path

import pytest
from flask import Flask
from sqlalchemy.engine import make_url

from app.modules.yycj.asgi import IntegratedASGI, _prepare_runtime, _postgres_url


FAKE_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"


def _flask_app(database_url):
    app = Flask("yycj-integration-test")
    app.config["SQLALCHEMY_DATABASE_URI"] = database_url
    return app


def test_yycj_uses_the_flask_postgres_database_and_main_bot(monkeypatch):
    monkeypatch.setenv("YYCJ_ENABLED", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("YYCJ_EMBEDDED", raising=False)
    monkeypatch.setenv("TG_BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("BOT_TOKEN", "different-token-must-be-ignored")
    monkeypatch.setenv("ADMIN_ID", "42")
    monkeypatch.delenv("ADMIN_IDS", raising=False)
    monkeypatch.delenv("YYCJ_ADMIN_IDS", raising=False)
    monkeypatch.setenv("WEBHOOK_HOST", "https://old-yycj.example/webhook")
    monkeypatch.setenv("WEBAPP_URL", "https://shanxiu.example")
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN", raising=False)

    app = _flask_app("postgresql+psycopg2://dbuser:dbpass@postgres.internal:5432/shanxiu")
    assert _prepare_runtime(app) is True

    shared = make_url(os.environ["DATABASE_URL"])
    assert shared.get_backend_name() == "postgresql"
    assert (shared.host, shared.port, shared.database, shared.username, shared.password) == (
        "postgres.internal", 5432, "shanxiu", "dbuser", "dbpass"
    )
    assert os.environ["BOT_TOKEN"] == FAKE_TOKEN
    assert os.environ["WEBHOOK_HOST"] == ""
    assert os.environ["YYCJ_EMBEDDED"] == "1"
    assert os.environ["ADMIN_IDS"] == "42"
    assert os.environ["WEBAPP_URL"] == "https://shanxiu.example/app/"


def test_sqlite_flask_database_disables_yycj_even_if_env_says_postgres(monkeypatch):
    monkeypatch.setenv("YYCJ_ENABLED", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://elsewhere/db")
    app = _flask_app("sqlite:///:memory:")

    assert _postgres_url(app) is None
    assert _prepare_runtime(app) is False
    assert os.environ["YYCJ_ENABLED"] == "0"


@pytest.mark.asyncio
async def test_integrated_asgi_routes_legacy_flask_and_disables_unconfigured_yycj():
    import httpx

    flask_app = Flask("route-test")

    @flask_app.get("/legacy")
    def legacy():
        return "shanxiu"

    integrated = IntegratedASGI(flask_app, None)
    transport = httpx.ASGITransport(app=integrated)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        legacy = await client.get("/legacy")
        api = await client.get("/api/health")
        miniapp = await client.get("/app")
        second_webhook = await client.post("/webhook")

    assert (legacy.status_code, legacy.text) == (200, "shanxiu")
    assert api.status_code == 503
    assert miniapp.status_code == 503
    assert second_webhook.status_code == 404


def test_bridge_registers_namespaced_handlers_on_ptb():
    from telegram.ext import Application
    from app.modules.yycj.bridge import register_yycj_handlers

    application = Application.builder().token(FAKE_TOKEN).build()
    register_yycj_handlers(application)

    assert len(application.handlers[-3]) == 3
    assert len(application.handlers[95]) == 1
    assert application.updater is not None
    # Registration alone does not start a second polling consumer.
    assert application.updater.running is False


@pytest.mark.asyncio
async def test_private_bridge_only_routes_yycj_commands_and_menu(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    runtime = Path(__file__).resolve().parents[2] / "app" / "modules" / "yycj" / "runtime"
    monkeypatch.syspath_prepend(str(runtime))
    from app.modules.yycj import bridge

    feed = AsyncMock()
    monkeypatch.setattr(bridge, "_feed_aiogram", feed)
    monkeypatch.setattr(bridge, "_has_yycj_private_context", AsyncMock(return_value=False))

    def update(text):
        message = SimpleNamespace(
            text=text,
            caption=None,
            from_user=SimpleNamespace(id=42),
            chat=SimpleNamespace(id=42),
        )
        return SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(type="private"),
        )

    await bridge._route_yycj_private_message(update("/points"), None)
    await bridge._route_yycj_private_message(update("123456"), None)
    feed.assert_not_awaited()

    await bridge._route_yycj_private_message(update("/admin"), None)
    feed.assert_awaited_once()
    feed.reset_mock()
    await bridge._route_yycj_private_message(update("🔍 搜索灯笼"), None)
    feed.assert_awaited_once()


def test_yycj_start_deep_link_is_separated_from_shanxiu_start(monkeypatch):
    from pathlib import Path

    runtime = Path(__file__).resolve().parents[2] / "app" / "modules" / "yycj" / "runtime"
    monkeypatch.syspath_prepend(str(runtime))
    from app.modules.yycj.bridge import _is_yycj_start

    assert _is_yycj_start("/start 123e4567-e89b-12d3-a456-426614174000")
    assert _is_yycj_start("/start s_123e4567-e89b-12d3-a456-426614174000")
    assert not _is_yycj_start("/start")
    assert not _is_yycj_start("/start admin_login_token")


def test_configured_yycj_admin_url_targets_original_workspace(monkeypatch):
    from app.modules.core import routes as core_routes

    monkeypatch.setenv("YYCJ_ENABLED", "1")
    monkeypatch.setenv("WEBAPP_URL", "https://shanxiu.example/app/")

    assert core_routes._configured_builtin_yycj_admin_url() == "https://shanxiu.example/app/desk.html"


@pytest.mark.asyncio
async def test_yycj_admin_start_payload_uses_core_start_handler(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.modules.core import routes as core_routes

    monkeypatch.setattr(core_routes, "_configured_builtin_yycj_admin_url", lambda: "https://shanxiu.example/app/desk.html")
    monkeypatch.setattr(core_routes, "global_flask_app", None)
    message = SimpleNamespace(
        reply_text=AsyncMock(),
    )
    user = SimpleNamespace(id=42, username="test_admin", first_name="Test", last_name="Admin")
    chat = SimpleNamespace(id=42, type="private")
    update = SimpleNamespace(
        message=message,
        effective_user=user,
        effective_chat=chat,
    )
    context = SimpleNamespace(args=["yycj_admin"], application=SimpleNamespace(bot_data={}))

    await core_routes.cmd_start(update, context)

    message.reply_text.assert_awaited_once()
    reply_markup = message.reply_text.await_args.kwargs["reply_markup"]
    button = reply_markup.inline_keyboard[0][0]
    assert button.web_app.url == "https://shanxiu.example/app/desk.html"


@pytest.mark.asyncio
async def test_yycj_target_user_start_payload_prefills_admin_proxy_form(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.modules.core import routes as core_routes

    monkeypatch.setattr(core_routes, "_configured_builtin_yycj_admin_url", lambda: "https://shanxiu.example/app/desk.html")
    monkeypatch.setattr(core_routes, "global_flask_app", None)
    message = SimpleNamespace(reply_text=AsyncMock())
    user = SimpleNamespace(id=42, username="test_admin", first_name="Test", last_name="Admin")
    chat = SimpleNamespace(id=42, type="private")
    update = SimpleNamespace(message=message, effective_user=user, effective_chat=chat)
    context = SimpleNamespace(args=["yycj_admin_734567"], application=SimpleNamespace(bot_data={}))

    await core_routes.cmd_start(update, context)

    reply_markup = message.reply_text.await_args.kwargs["reply_markup"]
    button = reply_markup.inline_keyboard[0][0]
    assert button.web_app.url == "https://shanxiu.example/app/desk.html?target_user_id=734567"


def test_targeted_yycj_deep_link_opens_proxy_editor_without_changing_user_submission_flow():
    root = Path(__file__).resolve().parents[2]
    workspace = (root / "app/modules/yycj/runtime/miniapp/workspace.js").read_text()
    desk = (root / "app/modules/yycj/runtime/miniapp/desk.html").read_text()
    proxy = (root / "app/modules/yycj/runtime/miniapp/admin-proxy.js").read_text()
    user_publish = (root / "app/modules/yycj/runtime/miniapp/publish-ui.js").read_text()

    assert "get('target_user_id')" in workspace
    assert "route(proxyTarget?'review':'overview',proxyTarget?'listings':undefined)" in workspace
    assert "workspaceProxyDetails" in workspace and "proxyUid" in workspace
    assert "workspace.js?v=20261220a" in desk
    assert "/api/admin/listings/proxy" in proxy
    assert "/api/posts" in user_publish
