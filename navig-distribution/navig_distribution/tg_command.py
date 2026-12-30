"""`/vacation` — see and flip vacation mode from the chat, through the plugin command seam.

Vacation mode is one switch (``vacation.config.enabled``) that every vacation job reads: the
morning digest, the Telegram sync and the health alert all skip themselves while it is off.
Until now flipping it meant a shell on the brain; this puts it one message away.

``/vacation``      — the status card (on/off, quiet hours, today's allowance, waiting rows)
``/vacation on``   — turn intake on (drafting only: nothing is sent without approval)
``/vacation off``  — turn it off; stored messages stay stored

Turning it on never sends anything to anyone: replies still need their own approval press.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

_ON = frozenset({"on", "enable", "start", "1", "yes"})
_OFF = frozenset({"off", "disable", "stop", "0", "no"})


def _summary() -> dict[str, Any]:
    from navig_distribution import vacation as mode

    cfg = mode.config()
    usage = mode.usage()
    return {"config": cfg, "usage": usage, "pending": len(mode.inbox(limit=500))}


def parse(text: str) -> str:
    """``"on"``, ``"off"``, ``"status"`` — or ``"unknown"`` for an argument we don't take."""
    parts = (text or "").strip().split()
    if parts and parts[0].startswith("/"):
        parts = parts[1:]
    if not parts:
        return "status"
    word = parts[0].lower()
    if word in _ON:
        return "on"
    if word in _OFF:
        return "off"
    if word in {"status", "state"}:
        return "status"
    return "unknown"


def status_card(summary: dict[str, Any], *, note: str = "") -> Any:
    """The status as a ``Card``; the caller sends it with ``card_transport``."""
    from navig.telegram.card_doc import Card, Para, Raw, Table

    cfg = summary.get("config") or {}
    usage = summary.get("usage") or {}
    quiet = cfg.get("quiet_hours") or {}
    on = bool(cfg.get("enabled"))
    card = Card("Vacation mode", glyph="🏖", meta="on" if on else "off")
    if note:
        card.add(Para(Raw(f"<b>{note}</b>")))
    rows = [
        [Raw("State"), Raw("on — drafting replies" if on else "off — nothing runs")],
        [Raw("Digest"), Raw(f"{cfg.get('digest_at', '—')} daily" if on else "silent while off")],
        [
            Raw("Quiet"),
            Raw(f"{quiet.get('start', '—')}–{quiet.get('end', '—')} ({quiet.get('timezone', '—')})"),
        ],
        [Raw("Today"), Raw(f"{usage.get('sent', 0)}/{usage.get('cap', cfg.get('daily_cap', 0))} answered")],
        [Raw("Waiting"), Raw(str(summary.get("pending", 0)))],
    ]
    card.add(Table(header=["Setting", "Now"], rows=rows, bordered=False))
    card.footer = "/vacation off to stop" if on else "/vacation on to start — nothing sends without your approval"
    return card


async def handle_vacation(
    channel: Any, chat_id: int, user_id: int = 0, text: str = "", is_group: bool = False
) -> None:
    """Answer ``/vacation [on|off]``. Never raises into the dispatcher.

    The switch flips only in a private chat: a group sees the status, never a toggle.
    """
    from navig.telegram import card_transport

    action = parse(text)
    note = ""
    try:
        if action in {"on", "off"} and is_group:
            note = "Switch vacation mode from a private chat with the bot."
        elif action in {"on", "off"}:
            from navig_distribution import vacation as mode

            mode.save_config(enabled=action == "on")
            note = "Vacation mode is on." if action == "on" else "Vacation mode is off."
            logger.info("vacation mode %s from the chat (user %s)", action, user_id)
        elif action == "unknown":
            note = "Use /vacation, /vacation on or /vacation off."
        summary = _summary()
    except Exception as exc:  # noqa: BLE001 — answer with the error, not silence
        logger.warning("/vacation failed: %s", exc)
        from navig.telegram.card_doc import Card, Para, Raw

        card = Card("Vacation mode", glyph="🏖", meta="error")
        card.add(Para(Raw(f"<aside>Could not read vacation mode — <code>{str(exc)[:80]}</code></aside>")))
        await card_transport.send_card(channel, chat_id, card)
        return
    await card_transport.send_card(channel, chat_id, status_card(summary, note=note))


__all__ = ["handle_vacation", "parse", "status_card"]
