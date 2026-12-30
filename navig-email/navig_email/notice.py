"""Rule-matched mail → one Telegram message that can be acted on.

The old path rendered a single line per match and handed the text to the notifier with no
keyboard at all, so a matched newsletter arrived as an unformatted blob with nothing to
press. This module owns the presentation:

* one email is its own notification: its subject, the sender, a cleaned preview (preheaders and
  browser nag lines dropped), and where it arrived. Many different emails at once are one list;
  routine mail from one sender is one growing card (:mod:`navig_email.grouping`);
* an email that asks for something is shown as that task and its deadline (:mod:`navig_email.ask`),
  security and recovery mail as the event it reports (:mod:`navig_email.event`), a one-time code as
  the code (:mod:`navig_email.code_card`);
* buttons: **Read** (the whole email, in this same card), **To calendar** (when it names a
  deadline), **Reply** (generate a draft in the outbox, which then carries the usual approve /
  cancel buttons), **Archive**, **Filter** (what this sender may notify about), **Open** (the
  Gmail thread) and **Close**, which deletes the notification and leaves the email alone.
  Code, account-recovery and security mail gets no Read and no Reply.

Buttons carry server-side tokens (``mr:`` in :mod:`navig_email.tg`), never message
content, and they only appear when this NAVIG can route plugin buttons.
"""

from __future__ import annotations

import re
from typing import Any

from navig_email._compat import escape_html as esc
from navig_email.messages import display_name

SNIPPET_CHARS = 170
#: This many different notifications in one pass get a message each; more become one list.
MAX_BLOCKS = 4
#: Emails listed in one message.
LISTED = 15

#: Lines senders put above the content; noise in a notification.
_NOISE = re.compile(
    r"(?:ce message ne s'affiche pas correctement|view (?:this email )?in (?:your |a )?browser|"
    r"voir (?:ce message |cet e-?mail )?dans (?:votre |le )?navigateur|"
    r"unsubscribe|se d[eé]sabonner|d[eé]sabonner|manage (?:your )?preferences)",
    re.IGNORECASE,
)
_WHITESPACE = re.compile(r"\s+")


def clean_snippet(text: str, *, limit: int = SNIPPET_CHARS) -> str:
    """Collapse HTML/whitespace and drop the browser-nag / preheader noise."""
    flat = _WHITESPACE.sub(" ", re.sub(r"<[^>]+>", " ", str(text or ""))).strip()
    flat = _NOISE.sub("", flat)
    # Newsletters separate fields with runs of * _ = ~ and repeat their preheader;
    # neither is content, and a raw "****" run in a notification reads as corruption.
    flat = re.sub(r"[*_=~]{3,}", " · ", flat)
    flat = re.sub(r"(?: · ){2,}", " · ", flat).strip(" -·|")
    # A preheader is often the same sentence twice (hidden + visible): keep it once.
    parts = [p.strip() for p in flat.split(" · ") if p.strip()]
    deduped: list[str] = []
    for part in parts:
        if not deduped or deduped[-1].lower() != part.lower():
            deduped.append(part)
    flat = " · ".join(deduped)
    if len(flat) <= limit:
        return flat
    cut = flat[:limit]
    for separator in (". ", " · ", " | ", "; "):
        position = cut.rfind(separator)
        if position >= limit // 3:
            return cut[: position + 1].rstrip() + "…"
    return cut.rstrip() + "…"


def _time(value: str) -> str:
    from navig_email.event import when

    return when(value)


def render(items: list[dict[str, Any]]) -> tuple[str, list[list[dict[str, Any]]] | None]:
    """``(text, keyboard)`` for one email, or for a list of several. Pure — tested directly."""
    if len(items) > 1:
        return _list(items), _list_buttons(items)
    item = items[0]
    if _event_kind(item):
        from navig_email import event

        return event.render(item), buttons(item)
    if _sensitive(item):
        from navig_email import code_card

        item = _with_code(item)
        return code_card.text(item, full=False), code_card.buttons(item, full=False)
    return _single(item), buttons(item)


def _with_code(item: dict[str, Any]) -> dict[str, Any]:
    """*item* with the code the extractor judged, for a code mail that came through a rule."""
    if item.get("code"):
        return item
    from navig_email.priority import _code_of

    return {**item, "code": _code_of(item)}


def _line(item: dict[str, Any]) -> str:
    """One email of a list (Telegram HTML): who, and what it says. Never a code or a link."""
    from navig_email import ask, code_card, event

    if _event_kind(item):
        return event.render(item).split("\n", 1)[0]
    if _sensitive(item):
        return code_card.text(_with_code(item), full=False).split("\n", 1)[0]
    if asked := ask.read(item):
        due = ask.due_text(asked)
        return f"📌 {esc(ask.headline(item, asked))}" + (f" · <b>{esc(due)}</b>" if due else "")
    said = (item.get("learned") or {}).get("headline") or str(item.get("subject") or "—")
    return f"• <b>{esc(display_name(str(item.get('from') or '')) or '?')}</b>: {esc(str(said)[:140])}"


def _list(items: list[dict[str, Any]]) -> str:
    from navig_email.event import t

    lines = [f"📬 <b>{esc(t('list_title', n=len(items)))}</b>", *(_line(item) for item in items[:LISTED])]
    if len(items) > LISTED:
        lines.append(f"<i>{esc(t('list_more', n=len(items) - LISTED))}</i>")
    return "\n".join(lines)


def _list_buttons(items: list[dict[str, Any]]) -> list[list[dict[str, str]]] | None:
    """Read (then pick one) and Close. Sensitive mail is only opened in its mailbox."""
    from navig_email import tg
    from navig_email.event import t
    from navig_email.plugin import buttons_supported

    if not buttons_supported():
        return None
    mails = [
        {**tg.ref(item), "name": f"{display_name(str(item.get('from') or ''))}: {item.get('subject') or '—'}"[:60]}
        for item in items[:LISTED] if item.get("id") and not _sensitive(item)
    ]
    read = [tg.button(t("btn_read"), "em.pick", {"mails": mails})] if mails else []
    return [[*read, tg.button(t("btn_close"), "em.close", {})]]


def _rule_name(rule: str) -> str:
    """The rule's name without the note in brackets about where the rule comes from."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", rule)[:60]


def _single(item: dict[str, Any]) -> str:
    """One ordinary email: its own subject is the headline, then who, a preview and where."""
    from navig_email import ask

    if asked := ask.read(item):
        return ask.render(item, asked)
    if item.get("learned"):
        from navig_email import event

        return event.render_learned(item)
    sender = str(item.get("from") or "")
    addr = address_of(sender)
    who = esc(display_name(sender) or "?")
    lines = [f"✉️ <b>{esc(str(item.get('subject') or '(sans objet)')[:140])}</b>",
             who + (f" · <code>{esc(addr)}</code>" if addr and addr != display_name(sender) else "")]
    if snippet := clean_snippet(str(item.get("body") or item.get("snippet") or ""), limit=280):
        lines.append(f"<i>{esc(snippet)}</i>")
    source = " · ".join(str(p) for p in (
        item.get("mailbox"), item.get("identity_label") or item.get("identity"),
        _time(str(item.get("date") or "")), _rule_name(str(item.get("rule") or ""))) if p)
    if source:
        lines.append(f"📥 {esc(source)}")
    return "\n".join(lines)


def _redact(text: str, code: str) -> str:
    """*text* with every occurrence of *code* masked — the subject and snippet of a code mail
    carry the code too ("482913 is your code"), and the message must never show it in full."""
    if not code:
        return text
    from navig_email.otp.regexes import mask_code

    # "482913" is also written "482 913" or "482-913".
    digits = re.sub(r"[\s\-.]", "", code) or code
    spaced = r"[\s\-.]?".join(re.escape(char) for char in digits)
    return re.sub(spaced, lambda _m: mask_code(digits), text)


def _sensitive(item: dict[str, Any]) -> str:
    """``otp`` / ``security`` / ``recovery`` for mail that must not be answered from a card."""
    if item.get("priority"):
        return str(item["priority"])
    from navig_email import priority

    return priority.classify(item)


def _event_kind(item: dict[str, Any]) -> str:
    """``security`` / ``recovery`` for mail that reports an event; ``""`` for the rest."""
    kind = _sensitive(item)
    return kind if kind in ("security", "recovery") and not item.get("code") else ""


def address_of(value: str) -> str:
    """``"Mia Bennett <mia@x.io>"`` → ``mia@x.io`` (copyable, never the display name)."""
    text = str(value or "")
    if "<" in text and ">" in text:
        return text.rsplit("<", 1)[-1].split(">", 1)[0].strip()
    return text.strip() if "@" in text else ""


def buttons(item: dict[str, Any]) -> list[list[dict[str, str]]] | None:
    """The actions for one email, when plugin callbacks are routable."""
    from navig_email.plugin import buttons_supported

    if not buttons_supported():
        return None
    from navig_email import event, tg

    if not _event_kind(item):
        return tg.mail_rows(item) if item.get("id") else None
    found = event.read(item)
    first = []
    if message_id := str(item.get("id") or ""):
        label = event.t("btn_me" if found["kind"] == "signin" else "btn_close")
        first.append(tg.button(label, "em.dismiss", {"msg": message_id}))
    if found["page"]:
        first.append({"text": event.t("btn_secure"), "url": found["page"]})
    url = str(item.get("url") or "")
    return [row for row in (first, [{"text": event.t("btn_open"), "url": url}] if url else []) if row] or None
