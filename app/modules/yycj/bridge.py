"""Selective update bridge from Shanxiu's sole PTB consumer to YYCJ handlers."""
from __future__ import annotations

import logging
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logger = logging.getLogger(__name__)

_YYCJ_CALLBACK_PREFIXES = (
    "session_request:",
    "session_accept:",
    "session_reject:",
    "session_end:",
    "session_praise:",
    "share_go:",
    "shift:",
    "admin_post_ok:",
    "admin_post_no:",
    "admin_report_ok:",
    "admin_report_no:",
    "admin_rev_",
)
_YYCJ_CALLBACK_PATTERN = r"^(?:session_(?:request|accept|reject|end|praise):|share_go:|shift:|admin_(?:post_ok|post_no|report_ok|report_no|rev_))"
_COMMAND_RE = re.compile(r"^/(\w+)(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$", re.DOTALL)
_YYCJ_PRIVATE_COMMANDS = {"admin", "session_messages", "search"}


def _is_yycj_start(text: str) -> bool:
    match = _COMMAND_RE.match(text or "")
    if not match or match.group(1).lower() != "start":
        return False
    payload = (match.group(2) or "").strip()
    if not payload:
        return False
    try:
        from bot.services.share_gate import parse_start_payload
        _kind, lamp_id = parse_start_payload(payload)
        return bool(lamp_id)
    except Exception:
        logger.exception("Could not parse YYCJ /start payload")
        return False


async def _feed_aiogram(update: Update) -> None:
    """Convert the PTB update back to Telegram JSON and feed the shared bot."""
    from aiogram.types import Update as AiogramUpdate
    from bot.main import bot as yycj_bot, dp as yycj_dispatcher

    payload = update.to_dict()
    aiogram_update = AiogramUpdate.model_validate(payload, context={"bot": yycj_bot})
    await yycj_dispatcher.feed_update(yycj_bot, aiogram_update)


async def _open_yycj(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat:
        raise ApplicationHandlerStop
    if chat.type != "private":
        await message.reply_text("请私聊机器人打开 YYCJ 服务。")
        raise ApplicationHandlerStop

    try:
        from bot.main import _menu_webapp_url
        from bot.config import get_settings
        url = _menu_webapp_url(get_settings().normalized_webapp_url)
    except Exception:
        logger.exception("Could not build YYCJ Mini App URL")
        url = ""
    if not url:
        await message.reply_text("YYCJ Mini App 尚未配置公开 HTTPS 地址，请设置 WEBAPP_URL 或 RAILWAY_PUBLIC_DOMAIN。")
        raise ApplicationHandlerStop

    await message.reply_text(
        "打开 YYCJ：",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("打开 YYCJ", web_app=WebAppInfo(url=url))
        ]]),
    )
    raise ApplicationHandlerStop


async def _route_yycj_start(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat or chat.type != "private" or not _is_yycj_start(message.text or ""):
        return
    try:
        await _feed_aiogram(update)
    except Exception:
        logger.exception("YYCJ start deep-link processing failed")
        await message.reply_text("此 YYCJ 链接暂时无法打开，请稍后重试。")
    raise ApplicationHandlerStop


async def _route_yycj_callback(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not isinstance(query.data, str):
        return
    if not query.data.startswith(_YYCJ_CALLBACK_PREFIXES):
        return
    try:
        await _feed_aiogram(update)
    except Exception:
        logger.exception("YYCJ callback processing failed")
        try:
            await query.answer("操作暂时无法完成，请稍后重试。", show_alert=True)
        except Exception:
            pass
    # Prevent Shanxiu's general callback handler from also answering/editing a
    # YYCJ callback. The namespaced prefixes are reserved for the YYCJ module.
    raise ApplicationHandlerStop


async def _route_yycj_private_message(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat or chat.type != "private":
        return

    text = message.text or message.caption or ""
    match = _COMMAND_RE.match(text)
    if match:
        command = match.group(1).lower()
        # Shanxiu owns /start, /help and all its own commands. Only explicit
        # YYCJ commands cross the bridge, even while a YYCJ FSM is active.
        if command not in _YYCJ_PRIVATE_COMMANDS:
            return
    elif not _is_explicit_yycj_menu_text(text):
        if not await _has_yycj_private_context(message):
            return

    try:
        await _feed_aiogram(update)
    except Exception:
        logger.exception("YYCJ private-message processing failed")


def _is_explicit_yycj_menu_text(text: str) -> bool:
    """Menu replies are explicit YYCJ input; arbitrary text is not."""
    try:
        from bot.handlers.search import MENU_TEXTS
        return (text or "").strip() in MENU_TEXTS
    except Exception:
        logger.exception("Could not load YYCJ menu text allowlist")
        return False


async def _has_yycj_private_context(message) -> bool:
    """Forward ordinary text/media only during an active YYCJ FSM or session."""
    user = getattr(message, "from_user", None)
    chat = getattr(message, "chat", None)
    if not user or not chat:
        return False
    try:
        from aiogram.fsm.storage.base import StorageKey
        from bot.main import bot as yycj_bot, dp as yycj_dispatcher

        key = StorageKey(bot_id=yycj_bot.id, chat_id=chat.id, user_id=user.id)
        if await yycj_dispatcher.storage.get_state(key):
            return True

        from bot.services import session_service
        return bool(await session_service.get_active_for_user(user.id))
    except Exception:
        logger.exception("Could not check YYCJ private conversation state")
        return False


def register_yycj_handlers(application) -> None:
    """Attach YYCJ entry and bridge handlers to the existing PTB application."""
    # Earlier group than Shanxiu's /start handler lets valid YYCJ share links
    # take the YYCJ path; ordinary /start keeps the existing Shanxiu behavior.
    application.add_handler(CommandHandler("start", _route_yycj_start), group=-3)
    application.add_handler(CommandHandler("yycj", _open_yycj), group=-3)
    application.add_handler(
        CallbackQueryHandler(_route_yycj_callback, pattern=_YYCJ_CALLBACK_PATTERN),
        group=-3,
    )
    # YYCJ session/admin text flows are private-chat only. The dispatcher has
    # no polling/webhook of its own and is invoked only by these PTB handlers.
    application.add_handler(
        MessageHandler(filters.ALL, _route_yycj_private_message),
        group=95,
    )
