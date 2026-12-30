"""Routine mail from one sender: one quiet card that grows, not a card for each email.

Publishing twenty apps sends twenty "Your submission has been processed" mails in an evening, and
each one rang the phone. The first is now a short notification; the next ones from the same sender
are added to that same message without a sound::

    🔔 Microsoft Partner Center · 12
    Submission processed
    • Digital Rain Matrix Screensaver
    • Vortext Screensaver

Only automatic mail is joined, or mail whose subject follows the same pattern as the one before.
Anything that asks for something, reports a problem, concerns money or carries a code or a security
notice keeps a message of its own. The group closes after :data:`WINDOW` without news, or when the
operator closes the card: the next email then starts a new one, with a sound.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from navig_email.messages import address

logger = logging.getLogger("navig_email")

#: A group stays open this long after its last email.
WINDOW = timedelta(hours=6)
#: Emails kept in one card, and how many of them are listed.
KEEP = 40
SHOWN = 15
_STATE = "mail.group:"
#: Two subjects follow one pattern when they share at least this many words, in the same places.
_SHARED_WORDS = 4
_REPLY = re.compile(r"^\s*(?:re|fwd?|tr|aw|sv|rép|отв|ответ)\s*:", re.I)

#: Never folded silently into a card that was already read.
_PROBLEM = re.compile(
    r"\b(?:fail(?:ed|ure|s)?|reject(?:ed|ion)|declin\w+|error|problem|suspend\w*|block(?:ed)?|expir\w+|overdue|denied"
    r"|cancel\w*|incident|outage|down|warning|urgent|important|critical|violation|dispute|chargeback|invoice|payment|refund"
    r"|action (?:required|needed)|attention|needs? your"
    r"|[ée]chec|[ée]chou\w+|refus\w*|rejet\w*|erreur|probl[èe]me|suspendu\w*|bloqu\w+|expir\w+|annul\w+|impay\w+|facture|paiement"
    r"|remboursement|mise en demeure)\b"
    r"|ошибк|отклон|отказ|сбой|пробл|приостанов|заблок|истек|истёк|отмен|срочно|важно|счёт|счет|оплат|плат[её]ж|возврат", re.I)
_LOUD_CATEGORIES = {"security", "payment", "problem", "message"}

#: Subjects known by heart, so the card says what happened in the operator's language.
_KNOWN: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^Your submission for (?:your )?(?:\w+ )?(?P<what>.+?) has been (?:successfully )?processed\.?$", re.I),
     "known_store_processed"),
    (re.compile(r"^IARC Live Rating Notice:\s*(?P<what>.+)$", re.I), "known_store_rating"),
)


def supported() -> bool:
    """Whether the installed core can rewrite a message it has already sent."""
    try:
        from navig.notify import feed, publish, telegram_sync
    except ImportError:
        return False
    return hasattr(feed, "revise") and hasattr(telegram_sync, "edit_copy") and hasattr(publish, "publish_sync")


def own_card(item: dict[str, Any]) -> bool:
    """Mail that is never joined to others: a task, a problem, a code, a security notice."""
    from navig_email import ask, notice

    category = (item.get("learned") or {}).get("category")
    return bool(notice._sensitive(item) or ask.read(item) or category in _LOUD_CATEGORIES
                or _PROBLEM.search(str(item.get("subject") or "")))


def routine(item: dict[str, Any]) -> bool:
    """Automatic mail that only informs."""
    from navig_email import ask

    machine = item.get("automated") or ask.automatic(str(item.get("body") or item.get("snippet") or ""))
    return bool(machine) and not own_card(item)


# ── what the card says ──────────────────────────────────────────────────────


def _subject(item: dict[str, Any]) -> str:
    from navig_email.event import _flat

    return _flat(item.get("subject"))[:200] or "—"


def _event(item: dict[str, Any]) -> tuple[str, str]:
    """``(what happened, to what)`` when the subject is known or was learned; else ``("", subject)``."""
    from navig_email.event import t

    subject = _subject(item)
    for pattern, key in _KNOWN:
        if found := pattern.match(subject):
            return t(key), found["what"].strip()
    learned = item.get("learned") or {}
    if learned.get("headline"):
        facts = [fact["value"] for fact in learned.get("facts") or []]
        return str(learned["headline"]), ", ".join(facts[:2])
    return "", subject


def _shared(first: list[str], second: list[str]) -> tuple[int, int]:
    """How many words two subjects share at the start and at the end."""
    head = 0
    while head < min(len(first), len(second)) and first[head] == second[head]:
        head += 1
    tail = 0
    while tail < min(len(first), len(second)) - head and first[-1 - tail] == second[-1 - tail]:
        tail += 1
    return head, tail


def same_pattern(one: str, two: str) -> bool:
    """"Your build A is ready" and "Your build B is ready", but never two mails of a conversation."""
    if _REPLY.match(one) or _REPLY.match(two):
        return False
    first, second = one.split(), two.split()
    head, tail = _shared(first, second)
    return head + tail >= max(_SHARED_WORDS, (min(len(first), len(second)) + 1) // 2)


def sections(items: list[dict[str, Any]]) -> list[tuple[str, list[tuple[str, dict[str, Any]]]]]:
    """``[(what happened, [(to what, email)])]``; the first is empty for mail without a pattern."""
    out: list[tuple[str, list[tuple[str, dict[str, Any]]]]] = []
    loose: list[tuple[str, dict[str, Any]]] = []
    plain: list[tuple[str, dict[str, Any]]] = []
    for item in items:
        what, detail = _event(item)
        if not what:
            loose.append((detail, item))
            continue
        found = next((lines for name, lines in out if name == what), None)
        if found is None:
            out.append((what, found := []))
        found.append((detail, item))
    while loose:
        first = loose[0]
        alike = [first, *(other for other in loose[1:] if same_pattern(first[0], other[0]))]
        loose = [other for other in loose if other not in alike]
        words = [subject.split() for subject, _item in alike]
        head = min((_shared(words[0], other)[0] for other in words[1:]), default=0)
        tail = min((_shared(words[0], other)[1] for other in words[1:]), default=0)
        middles = [" ".join(w[head:len(w) - tail]) for w in words]
        if len(alike) > 1 and all(middles):
            ends = (" ".join(words[0][:head]), "…", " ".join(words[0][len(words[0]) - tail:]) if tail else "")
            out.append((" ".join(end for end in ends if end),
                        [(middle, item) for middle, (_s, item) in zip(middles, alike, strict=True)]))
        else:
            plain += alike
    return [*out, ("", plain)] if plain else out


def _counted(lines: list[str]) -> list[str]:
    """Equal lines once, with how many times they came."""
    return [line if (n := lines.count(line)) == 1 else f"{line} ×{n}" for line in dict.fromkeys(lines)]


def render(items: list[dict[str, Any]]) -> str:
    """The card (Telegram HTML). Subjects only: the email itself opens from its button."""
    from navig_email._compat import escape_html as esc
    from navig_email.event import t, when
    from navig_email.messages import display_name

    last = items[-1]
    name = esc(display_name(str(last.get("from") or "")) or "?")
    shown = items[-SHOWN:]
    out = [f"🔔 <b>{name}</b>" + (f" · {len(items)}" if len(items) > 1 else "")]
    for what, found in sections(shown):
        details = [esc(line[:140]) for line in _counted([detail for detail, _item in found if detail])]
        if len(items) == 1:
            out.append(": ".join(part for part in (esc(what), *details) if part))
            continue
        if what:
            out.append(f"<i>{esc(what)}</i>" + ("" if details else f" ×{len(found)}"))
        out += [f"• {line}" for line in details]
    if len(items) > len(shown):
        out.append(f"<i>{esc(t('group_more', n=len(items) - len(shown)))}</i>")
    where = " · ".join(str(p) for p in (last.get("mailbox"), when(last.get("date"))) if p)
    if where:
        out.append(f"<i>{esc(where)}</i>")
    return "\n".join(out)


def buttons(items: list[dict[str, Any]]) -> list[list[dict[str, str]]] | None:
    """Read, filter, archive and close: for the card as a whole, not a row for each email."""
    from navig_email import tg
    from navig_email.event import t
    from navig_email.plugin import buttons_supported

    refs = [tg.ref(item) for item in items if item.get("id")]
    if not refs or not buttons_supported():
        return None
    if len(refs) == 1:
        read = tg.button(t("btn_read"), "em.read", refs[0])
    else:
        names = {id(item): detail for _what, found in sections(items[-SHOWN:]) for detail, item in found}
        listed = [{**tg.ref(item), "name": (names.get(id(item)) or _subject(item))[:60]}
                  for item in reversed(items[-SHOWN:]) if item.get("id")]
        read = tg.button(t("btn_read"), "em.pick", {"mails": listed})
    archive = t("btn_archive_all" if len(refs) > 1 else "btn_archive")
    return [
        [read, tg.button(t("btn_filter"), "em.filter", refs[-1])],
        [tg.button(archive, "em.archive_all", {"mails": refs}), tg.button(t("btn_close"), "em.close", {})],
    ]


# ── the open group ──────────────────────────────────────────────────────────


def _key(item: dict[str, Any], quiet: bool) -> str:
    return f"{_STATE}{'feed:' if quiet else ''}{address(str(item.get('from') or ''))}"


def _compact(item: dict[str, Any]) -> dict[str, Any]:
    """What the card needs of one email. Its text is not kept."""
    kept = {k: str(item.get(k) or "") for k in ("id", "thread_id", "from", "subject", "date", "url", "mailbox")}
    kept["automated"] = bool(routine(item))
    if item.get("learned"):
        kept["learned"] = item["learned"]
    return kept


def _open_group(key: str) -> dict[str, Any] | None:
    from navig_email.store import get_store

    try:
        state = json.loads(get_store().meta_get(key, "") or "null")
        fresh = datetime.fromisoformat(state["at"]) > datetime.now(timezone.utc) - WINDOW
        return state if fresh and state["feed"] and state["items"] else None
    except (ValueError, KeyError, TypeError):
        return None


def _save(key: str, feed_id: str, items: list[dict[str, Any]]) -> None:
    from navig_email.store import get_store

    get_store().meta_set(key, json.dumps(
        {"feed": feed_id, "at": datetime.now(timezone.utc).isoformat(), "items": items}, ensure_ascii=False))


def forget_closed(store: Any = None) -> None:
    """Drop the groups nothing can be added to any more; their subjects need not be kept."""
    from navig_email.store import get_store

    s = store or get_store()
    for row in s._read_all("SELECT key FROM meta WHERE key LIKE ?", (_STATE + "%",)):
        if _open_group(str(row[0])) is None:
            s._write("DELETE FROM meta WHERE key = ?", (str(row[0]),))


def _joins(item: dict[str, Any], state: dict[str, Any]) -> bool:
    if own_card(item):
        return False
    if routine(item) and all(old.get("automated") for old in state["items"]):
        return True
    return any(same_pattern(_subject(item), _subject(old)) for old in state["items"])


def deliver(batch: list[dict[str, Any]], *, quiet: bool = False, kind: str = "mail_priority") -> bool:
    """Announce *batch* (one sender): added to that sender's open card, or as a new one."""
    from navig_email import message_actions, notice, notify_compat

    key = _key(batch[0], quiet)
    state = _open_group(key)
    if state and all(_joins(item, state) for item in batch):
        known = {old["id"] for old in state["items"]}
        fresh = [_compact(item) for item in batch if str(item.get("id") or "") not in known]
        if not fresh:
            return True
        together = [*state["items"], *fresh]
        if len(together) <= KEEP and notify_compat.revise(
            state["feed"], render(together), keyboard=None if quiet else buttons(together),
            actions=message_actions.feed_actions(together, limit=SHOWN), telegram=not quiet,
        ):
            _save(key, state["feed"], together)
            return True
    if len(batch) > 1 or (routine(batch[0]) and not batch[0].get("learned")):
        text, keyboard = render(batch), None if quiet else buttons(batch)
    else:
        text, keyboard = notice.render(batch)
    actions = message_actions.feed_actions(batch, limit=SHOWN)
    if quiet:
        sent = notify_compat.record(text, kind=kind, actions=actions)
    else:
        sent = notify_compat.publish(text, kind=kind, keyboard=keyboard, actions=actions)
    if sent.ok and sent.feed_id and not any(own_card(item) for item in batch):
        _save(key, sent.feed_id, [_compact(item) for item in batch])
    return sent.ok


__all__ = ["KEEP", "SHOWN", "WINDOW", "buttons", "deliver", "forget_closed", "own_card", "render", "routine",
           "same_pattern", "sections", "supported"]
