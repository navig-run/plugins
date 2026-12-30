"""The mail notification, as a card you can read.

The old notification was one HTML blob: a `📧 title — N message(s)` line followed by up to
twenty `• rule — sender · subject` lines with an italic snippet each. It is information-dense
in exactly the way a chat message should not be: no hierarchy, no columns, nothing to press,
and a verification code buried mid-paragraph.

This module renders the same data as a card: a table you scan column-wise, the first snippet
as a quote, the code pulled out as its own line with a copy button, and a footer that says how
many were left out. Everything here is plain data in, ``Card`` out — the caller decides
whether it can be delivered (``navig.telegram.card_transport``), so a core without the card kit
keeps the text notification.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence

#: A code worth a copy button: 4–8 digits standing alone. Dates (2026-10-27), amounts
#: (19.99), times (12:30) and ids inside longer numbers must never become a button.
_CODE = re.compile(r"(?<![\d\-./:])(\d{4,8})(?![\d\-./:])")
#: How many rows a single notification shows before it says "and N more".
MAX_ROWS = 8


def _t(key: str) -> str:
    return {
        "mail.card.title": "Mail",
        "mail.card.rule": "Rule",
        "mail.card.from": "From",
        "mail.card.subject": "Subject",
        "mail.card.account": "account",
        "mail.card.more": "… and {n} more",
        "mail.card.code": "🔑 Copy code {code}",
        "mail.card.footer": "Tap a copy button — nothing is opened or replied to for you.",
        "mail.card.empty": "No message matched a rule.",
    }.get(key, "")


def code_in(*texts: str) -> str:
    """The first verification-style code across the given texts, or ``""``.

    Deliberately narrow: 4–8 digits standing alone. A date, an amount or an order id must not
    become a "copy code" button.
    """
    for text in texts:
        for match in _CODE.finditer(text or ""):
            return match.group(1)
    return ""


def _entries(source: Iterable[Any]) -> list[dict[str, Any]]:
    """Accept dicts (preferred) or the old ``• …`` HTML lines, and normalise."""
    out: list[dict[str, Any]] = []
    for item in source:
        if isinstance(item, Mapping):
            out.append(dict(item))
            continue
        line = str(item or "").strip()
        if not line:
            continue
        # Old shape: "• <b>rule</b> — who · subject" with an optional italic snippet line.
        parts = line.split("\n")
        head = parts[0].lstrip("• ").strip()
        snippet = parts[1].strip().strip("</i>").lstrip("<i>") if len(parts) > 1 else ""
        tag, _, rest = head.partition(" — ")
        who, _, subject = rest.partition(" · ")
        out.append(
            {
                "tag": re.sub(r"<[^>]+>", "", tag).strip(),
                "who": who.strip(),
                "subject": re.sub(r"<[^>]+>", "", subject).strip(),
                "snippet": re.sub(r"<[^>]+>", "", snippet).strip(),
            }
        )
    return out


def notification_card(
    entries: Sequence[Any],
    *,
    title: str = "",
    account: str = "",
    category: str = "",
) -> Any:
    """The mail notification as a ``Card``. Import the kit lazily so text-only hosts work."""
    from navig.telegram.card_doc import Button, Card, Para, Raw, Table

    rows_in = _entries(entries)
    meta_bits = [bit for bit in (account, category) if bit]
    meta = " · ".join(meta_bits) if meta_bits else f"{len(rows_in)} message(s)"

    card = Card(title or _t("mail.card.title"), glyph="📧", meta=meta)

    if not rows_in:
        card.add(Para(_t("mail.card.empty"), style="italic"))
        return card

    shown = rows_in[:MAX_ROWS]
    card.add(
        Table(
            header=[_t("mail.card.rule"), _t("mail.card.from"), _t("mail.card.subject")],
            rows=[
                [
                    Raw(f"<b>{_esc(entry.get('tag') or '—')}</b>"),
                    Raw(_esc(entry.get("who") or "—")),
                    Raw(_esc(entry.get("subject") or "—")),
                ]
                for entry in shown
            ],
            bordered=False,
        )
    )

    first = shown[0]
    code = str(first.get("code") or "") or code_in(
        str(first.get("subject") or ""), str(first.get("snippet") or "")
    )
    if first.get("snippet"):
        card.add(Para(Raw(f"<blockquote>{_esc(first['snippet'])}</blockquote>")))
    if code:
        card.add(Para(Raw(f"<p><b>🔑 {_esc(code)}</b></p>")))

    if len(rows_in) > len(shown):
        card.add(Para(_t("mail.card.more").replace("{n}", str(len(rows_in) - len(shown)))))

    if code:
        card.buttons(Button(_t("mail.card.code").replace("{code}", code), copy=code, style="primary"))
    card.footer = _t("mail.card.footer")
    return card


def _esc(value: Any) -> str:
    return (
        str(value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


__all__ = ["MAX_ROWS", "code_in", "notification_card"]
