"""Telegram delivery for companion results (quiz summaries, briefings)."""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

DEFAULT_CHAT_ENV = "NAVIG_COMPANION_TELEGRAM_CHAT"


def resolve_target(target: str | None = None) -> str | None:
    """Explicit flag, then config, then env. Returns None when unconfigured."""
    if target:
        return target
    try:
        from navig.config import get_config_manager

        configured = get_config_manager().get_live("telegram.chat_id", None)
        if configured:
            return str(configured)
    except Exception as exc:  # noqa: BLE001
        logger.debug("companion: telegram config unavailable: %s", exc)
    return os.environ.get(DEFAULT_CHAT_ENV) or None


def send(text: str, *, target: str | None = None, markdown: bool = True) -> int | None:
    """Send one message. Returns the chat id, or None when unconfigured.

    Raises the plugin's real error (missing token, unreachable API) instead of
    pretending the message went out.
    """
    chat = resolve_target(target)
    if not chat:
        return None
    try:
        from navig.telegram.api import telegram_send
    except ImportError as exc:
        raise RuntimeError(
            "Telegram delivery needs NAVIG core's telegram API (navig gateway running)"
        ) from exc
    return telegram_send(
        target=chat,
        message=text,
        parse_mode="Markdown" if markdown else "",
        disable_notification=False,
    )
