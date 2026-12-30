"""`/mail` — the Mailroom overview as a Telegram card, through the plugin command seam.

This is the first plugin command that answers in the chat, and it exists because the seam
does: before it, `navig_email` could only *push* a notice when mail arrived, never answer
"what is waiting?" when the operator asked.

The card is read-only on purpose. Sending mail from a chat is a separate decision (and needs
its own confirm step); what an operator wants from `/mail` is the state of the mailbox in one
look, with links out to the items that need attention.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

_FALLBACK = {
    "mail.title": "Mail",
    "mail.none": "Nothing waiting.",
    "mail.edge": "Edge",
    "mail.gmail": "Gmail",
    "mail.paper": "Paper mail",
    "mail.cron": "Scheduled",
    "mail.waiting": "Waiting",
    "mail.failed": "unavailable",
    "mail.hint": "Read-only here — the Mini App opens the full mailroom.",
    "mail.error": "The mailroom is not reachable right now.",
    "mail.refresh": "🔄 Refresh",
    "mail.deck": "📱 Open the mailroom",
}

#: The keys each section is summarised by, in the order they are worth reading.
_SECTIONS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "edge",
        "mail.edge",
        ("received", "accepted", "bounced", "rejected", "queued", "inbound", "outbound"),
    ),
    ("gmail", "mail.gmail", ("unread", "threads", "important", "starred")),
    ("paper", "mail.paper", ("waiting", "due", "tasks")),
    ("cron", "mail.cron", ("briefs", "jobs", "failed")),
)


def _t(key: str, **fields: object) -> str:
    text = _FALLBACK.get(key, "")
    for name, value in fields.items():
        text = text.replace("{" + name + "}", str(value))
    return text


def _num(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return f"{int(value)}"
    if isinstance(value, str):
        return value[:40]
    if isinstance(value, (list, tuple)):
        return str(len(value))
    if isinstance(value, dict):
        return str(len(value))
    return "—"


def overview_card(*, payload: dict[str, Any], deck_url: str = "") -> Any:
    """The Mailroom overview as a ``Card``; the caller sends it with ``card_transport``."""
    from navig.telegram.card_doc import Button, Card, Para, Raw, Table

    error = str(payload.get("error") or "")
    space = str(payload.get("space_name") or "")
    card = Card(
        _t("mail.title"),
        glyph="📬",
        meta=space or ("error" if error else ""),
    )

    if error:
        # `Raw` is markup, not a block: an aside has to arrive through Para.
        card.add(Para(Raw(f"<aside>{_t('mail.error')} — <code>{error[:80]}</code></aside>")))
    else:
        rows: list[list[Any]] = []
        for key, label_key, fields in _SECTIONS:
            section = payload.get(key)
            if not isinstance(section, dict):
                continue
            bits = [
                f"<b>{_num(section[f])}</b> {f}"
                for f in fields
                if f in section and section[f] not in (None, "", [], {})
            ]
            if not bits:
                bits = [f"<i>{_t('mail.waiting')}: {_num(section) if not isinstance(section, dict) else 0}</i>"]
            rows.append([Raw(_t(label_key)), Raw(" · ".join(bits))])
        if rows:
            card.add(
                Table(
                    header=[_t("mail.title"), _t("mail.waiting")],
                    rows=rows,
                    bordered=False,
                )
            )
        else:
            card.add(Raw(f"<p><i>{_t('mail.none')}</i></p>"))

    # No callback buttons: this card is answered from a plugin command, and a press that
    # needs a callback prefix would need the plugin to own one. A link out is the honest
    # action — the mailroom lives in the Mini App.
    if deck_url:
        card.buttons(Button(_t("mail.deck"), url=deck_url, style="primary"))
    card.footer = _t("mail.hint")
    return card


async def handle_mail(channel: Any, chat_id: int, user_id: int = 0, text: str = "") -> None:
    """Answer ``/mail`` with the overview card. Never raises into the dispatcher."""
    from navig.telegram import card_transport

    from navig_email import overview

    deck_url = ""
    try:
        deck_url = str(channel._get_deck_url() or "")
    except Exception:  # noqa: BLE001 — a missing deck must not stop the answer
        deck_url = ""

    try:
        payload = await overview.build_overview()
    except Exception as exc:  # noqa: BLE001 — answer with the error, not silence
        logger.warning("mail overview failed: %s", exc)
        payload = {"error": str(exc)[:120]}

    card = overview_card(payload=payload, deck_url=deck_url)
    await card_transport.send_card(channel, chat_id, card)


__all__ = ["handle_mail", "overview_card"]
