"""The real transport: NAVIG's Feed first, then the owner's private Telegram chat.

This is the only module that makes a calendar message leave the process, and it does it
through what the brain already has — ``navig.notify.publish`` (the Feed-first contract every
producer uses) and the running gateway's Telegram channel. No second bot, no direct Bot API
call, no router default routing: the router may deliver a type to a group chat, and a
calendar entry is private, so the Telegram half goes only to the chat
:func:`navig_calendar.identity.operator_private_chat` vouches for.

Outcomes are reported honestly. Telegram's answer has three shapes and they are kept apart:

* a Message came back → ``accepted``;
* Telegram said no (a description came back) → ``failed`` — safe to retry later;
* nothing came back and nothing was refused → ``ambiguous`` — it may have been delivered,
  so it is NOT retried.
"""

from __future__ import annotations

import logging
from typing import Any

from navig_calendar import identity, tg
from navig_calendar.compose import Message
from navig_calendar.i18n import language_for, t
from navig_calendar.watcher import Delivery, Outcome

logger = logging.getLogger(__name__)

__all__ = ["BrainDelivery", "bind_gateway", "delivery_health"]

_GATEWAY: Any = None


def bind_gateway(gateway: Any) -> None:
    """Remember the running gateway — its Telegram channel is the only sender used."""
    global _GATEWAY
    _GATEWAY = gateway


def _channel() -> Any:
    try:
        return (getattr(_GATEWAY, "channels", None) or {}).get("telegram")
    except Exception:  # noqa: BLE001
        return None


def _last_api_error() -> str:
    try:
        from navig.gateway.channels import telegram as channel_module  # noqa: PLC0415

        holder = getattr(channel_module, "_LAST_API_ERROR", None)
        return str(holder.get() or "") if holder is not None else ""
    except Exception:  # noqa: BLE001
        return ""


def _feed_actions(message: Message, lang: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """What the Feed row offers: act on a single entry in place, and open the calendar."""
    links: list[dict[str, Any]] = [{"label": "Calendar", "app": "calendar", "target": "section/today"}]
    focus = message.focus
    if focus is None or focus.get("source") == "planner":
        return [], links  # a Planner appointment has no entry of its own to open or act on
    # The OS opens this entry's sheet, not just the day (lib/app-focus on the OS side).
    links[0]["item"] = str(focus["key"])
    route = f"/calendar/occurrences/{focus['key']}/act"
    actions = [
        {"id": "done", "label": t("btn.done", lang), "route": route, "method": "POST", "body": {"action": "done", "surface": "feed"}},
        {"id": "started", "label": t("btn.started", lang), "route": route, "method": "POST", "body": {"action": "started", "surface": "feed"}},
        {"id": "snooze", "label": t("btn.snooze", lang), "route": route, "method": "POST", "body": {"action": "snooze", "value": 30, "surface": "feed"}},
    ]
    return actions, links


class BrainDelivery(Delivery):
    async def feed(self, principal: str, type_key: str, message: Message, intent: dict[str, Any]) -> tuple[Outcome, bool]:
        from navig.notify.publish import publish  # noqa: PLC0415

        from navig_calendar import agenda  # noqa: PLC0415

        lang = language_for(agenda.get_prefs(principal))
        actions, links = _feed_actions(message, lang)
        result = await publish(
            type_key, message.title, message.body,
            defer_telegram=True,  # Telegram is ours to send: to a verified private chat only
            actions=actions or None, links=links,
            data={"source": "calendar", "kind": message.kind, "intent_id": intent.get("id"), "why": message.reason},
            dedupe=f"calendar:{principal}:{intent.get('logical_key')}",
        )
        feed_id = str(result.get("feed_id") or "")
        if result.get("skipped") == "master_off":
            return Outcome("muted", "notifications are switched off", ref=feed_id), False
        state = "recorded" if feed_id else "failed"
        return Outcome(state, "" if feed_id else "the Feed row could not be written", ref=feed_id), bool(result.get("telegram_deferred"))

    async def telegram(self, principal: str, message: Message, intent: dict[str, Any], settings: dict[str, Any]) -> Outcome:
        chat_id, why = identity.operator_private_chat()
        if chat_id is None:
            return Outcome("unsafe", why)
        channel = _channel()
        if channel is None:
            return Outcome("not_configured", "the Telegram channel is not running in this brain")
        if getattr(channel, "_session", True) is None:
            return Outcome("failed", "the Telegram channel is not connected")
        lang = language_for(settings)
        view = tg.message_view(principal, chat_id, message, lang, intent_id=str(intent.get("id") or ""))
        sent = await tg._show(channel, chat_id, view)  # noqa: SLF001 - the surface's own send
        if isinstance(sent, dict) and sent.get("message_id") is not None:
            return Outcome("accepted", chat_id=chat_id, message_id=int(sent["message_id"]))
        refused = _last_api_error()
        if refused:
            return Outcome("failed", refused)
        return Outcome("ambiguous", "Telegram did not confirm the message")


def delivery_health() -> dict[str, Any]:
    """Whether a private Telegram delivery is possible right now, and why not if not."""
    chat_id, why = identity.operator_private_chat()
    channel = _channel()
    return {
        "telegram_linked": chat_id is not None,
        "telegram_private": chat_id is not None,
        "telegram_running": channel is not None and getattr(channel, "_session", True) is not None,
        "telegram_problem": why or ("" if channel is not None else "the Telegram channel is not running in this brain"),
        "brain_running": _GATEWAY is not None,
    }
