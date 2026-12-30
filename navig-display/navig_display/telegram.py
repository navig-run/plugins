"""The chat surface: a ``telegram:message`` hook plus preset buttons.

Core calls this hook for a *bare* natural-language message — after permissions, after
the open-prompt handlers, before the fuzzy command resolver and before a model turn.
Answering means sending the reply here and setting ``event.cancel``; returning without
doing either lets the message continue down the normal chain, which is what keeps the
plugin from ever swallowing a message it does not own.
"""

from __future__ import annotations

import asyncio
import html
import logging
from typing import Any

from . import control, ddc, nl

_log = logging.getLogger(__name__)

PREFIX = "disp:"
MODULE = "display"


def module_enabled() -> bool:
    """The module switch is the promise that "off means off" — honour it here too."""
    try:
        from navig.modules.registry import get_registry

        return bool(get_registry().is_enabled(MODULE))
    except Exception:  # noqa: BLE001 — an unreadable module state must not act on its own
        _log.debug("display: module state unreadable — treating it as off", exc_info=True)
        return False


def format_reply(outcome: control.Outcome) -> str:
    """HTML for one outcome: the headline, one line per monitor, errors in italics."""
    lines = [f"<b>{html.escape(control.headline(outcome))}</b>"]
    for row in outcome.rows:
        label = html.escape(row.monitor.label)
        if row.error is not None:
            lines.append(f"• {label} — <i>{html.escape(row.error)}</i>")
        elif row.percent is None:
            lines.append(f"• {label} — no DDC/CI")
        else:
            lines.append(f"• {label} — <b>{row.percent}%</b>")
    if outcome.note:
        lines.append(f"<i>{html.escape(outcome.note)}</i>")
    return "\n".join(lines)


def keyboard() -> list[list[dict[str, str]]]:
    """Presets and Restore under every reply — one tap is the point of the chat surface."""
    return [
        [
            {"text": "10%", "callback_data": f"{PREFIX}set:10"},
            {"text": "30%", "callback_data": f"{PREFIX}set:30"},
            {"text": "60%", "callback_data": f"{PREFIX}set:60"},
            {"text": "100%", "callback_data": f"{PREFIX}set:100"},
        ],
        [{"text": "↩ Restore", "callback_data": f"{PREFIX}restore"}],
    ]


async def handle_message(event: Any) -> None:
    """``telegram:message`` hook: answer a phrase this plugin owns, or leave it alone."""
    context = getattr(event, "context", None) or {}
    if getattr(event, "cancel", False):
        return  # another plugin answered this message first
    text = str(context.get("text") or "")
    intent = nl.parse(text)
    if intent is None:
        return
    if context.get("is_group"):
        return  # a group member's words must never dim the operator's own screens
    channel = context.get("channel")
    chat_id = context.get("chat_id")
    if channel is None or chat_id is None:
        return
    if not module_enabled():
        return

    try:
        outcome = await asyncio.to_thread(control.run, intent)
    except control.MonitorNotFound:
        # The phrase was ours but the target is not a connected monitor ("dim the
        # lights"): say nothing and let the message continue to the agent, which can
        # answer honestly instead of a monitor error.
        return
    except ddc.DisplayError as exc:
        await channel.send_message(chat_id, f"✗ {html.escape(str(exc))}", parse_mode="HTML")
        event.cancel = True
        return
    except Exception:  # noqa: BLE001 — an unexpected failure answers, never hangs the chat
        _log.warning("display: brightness request failed", exc_info=True)
        await channel.send_message(
            chat_id,
            "✗ Display control failed — see the NAVIG log for details.",
            parse_mode="HTML",
        )
        event.cancel = True
        return

    await channel.send_message(
        chat_id, format_reply(outcome), parse_mode="HTML", keyboard=keyboard()
    )
    event.cancel = True


async def _apply_button(data: str) -> control.Outcome | None:
    body = data[len(PREFIX) :]
    if body == "restore":
        return await asyncio.to_thread(control.restore)
    if body == "status":
        return await asyncio.to_thread(control.status)
    if body.startswith("set:"):
        try:
            level = int(body.split(":", 1)[1])
        except ValueError:
            return None
        return await asyncio.to_thread(control.set_level, level)
    return None


async def handle_callback(channel: Any, callback_query: dict[str, Any], data: str) -> None:
    """``disp:`` button press — same actions as the phrases, one tap away."""
    from navig.telegram.plugin_callbacks import answer

    try:
        outcome = await _apply_button(data)
    except ddc.DisplayError as exc:
        await answer(channel, callback_query, f"✗ {exc}", alert=True)
        return
    if outcome is None:
        await answer(channel, callback_query, "That button is not recognised.", alert=True)
        return
    await answer(channel, callback_query, control.headline(outcome))
    chat = (callback_query.get("message") or {}).get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is not None:
        await channel.send_message(
            chat_id, format_reply(outcome), parse_mode="HTML", keyboard=keyboard()
        )
