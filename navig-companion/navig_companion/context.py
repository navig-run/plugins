"""Context for companion thoughts and briefings.

Reads what NAVIG already knows, through public seams only:

* ``navig.notify.feed``  — the notification feed (Telegram and every other
  channel land here; the reader is what the deck bell shows).
* ``navig.spaces``       — active spaces and their next steps, when installed.
* the clock              — so a proactive line can mention what is imminent.

Everything is best-effort: one unavailable source must never silence the
companion, and it must say which sources were missing rather than inventing
facts.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)


def notifications(*, limit: int = 8, unread_only: bool = True) -> list[dict[str, Any]]:
    try:
        from navig.notify.feed import list_items

        return list(list_items(limit=limit, unread_only=unread_only))
    except Exception as exc:  # noqa: BLE001 - optional source
        logger.debug("companion: notification feed unavailable: %s", exc)
        return []


def spaces(*, limit: int = 5) -> list[str]:
    """One line per active space, if the spaces subsystem can answer."""
    try:
        from navig.spaces.briefing import build_spaces_briefing_lines  # type: ignore

        lines = build_spaces_briefing_lines()
        return [str(line) for line in lines if str(line).strip()][:limit]
    except Exception as exc:  # noqa: BLE001
        logger.debug("companion: spaces briefing unavailable: %s", exc)
        return []


def context_bundle(*, notification_limit: int = 8) -> dict[str, Any]:
    """The compact context the LLM gets for thoughts/briefing."""
    items = notifications(limit=notification_limit)
    return {
        "now": datetime.now().isoformat(timespec="minutes"),
        "notifications": [
            {
                "title": str(item.get("title") or ""),
                "body": str(item.get("body") or "")[:400],
                "type": str(item.get("type") or ""),
                "priority": str(item.get("priority") or "normal"),
                "created_at": str(item.get("created_at") or ""),
            }
            for item in items
        ],
        "spaces": spaces(),
    }


def context_prompt(bundle: dict[str, Any]) -> str:
    """Render the bundle as the user message for the LLM."""
    line = [f"Now: {bundle.get('now', '')}"]
    items = bundle.get("notifications") or []
    if items:
        line.append("Unread notifications:")
        for item in items:
            line.append(
                f"- [{item['type']}/{item['priority']}] {item['title']}: {item['body']}"
            )
    else:
        line.append("Unread notifications: none")
    space_lines = bundle.get("spaces") or []
    if space_lines:
        line.append("Active spaces:")
        line.extend(f"- {entry}" for entry in space_lines)
    return "\n".join(line)


THOUGHTS_SYSTEM = (
    "You are NAVIG's voice companion — a calm, precise operator's assistant. "
    "Give one short spoken reflection (2–4 sentences, 60 words max) grounded ONLY "
    "in the supplied context. Mention a pending notification or space only if it "
    "is actually in the context; never invent events, names or deadlines. If "
    "nothing notable is pending, say so briefly and offer one useful next action. "
    "No markdown, no lists — speakable prose."
)

BRIEF_SYSTEM = (
    "You are NAVIG's briefing voice. Summarise the supplied notifications in "
    "plain spoken prose (max 120 words), most important first. Never invent an "
    "item that is not in the context. If there are no unread items, say there is "
    "nothing pending. No markdown, no bullet symbols."
)
