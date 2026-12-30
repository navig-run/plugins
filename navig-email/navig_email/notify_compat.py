"""One way for navig-email to tell the operator, on any core.

A core with the Feed (``notify_operator(kind=...)``) records the message in NAVIG
OS and sends it to Telegram only while that kind's switch is on; an older core
only knows the bare Telegram send. :func:`notify` tries the newest call first and
drops what the installed core does not know (``actions``, ``kind``, then ``card``), so the
plugin keeps working on every published core.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Sent:
    """What became of one message, and where to find it again."""

    ok: bool
    feed_id: str = ""
    chat_id: int = 0
    message_id: int = 0


def record(text: str, *, kind: str, actions: Any = None) -> Sent:
    """Record the message in the Feed and send it nowhere else (a sender filter)."""
    from navig.notify import feed
    from navig.notify.publish import split_title

    title, body = split_title(text)
    item = feed.append(kind, title, body, data={"actions": actions} if actions else {},
                       dedupe=_same_day_key(kind, text))
    return Sent(bool(item.get("id")), str(item.get("id") or ""))


def feed_only(text: str, *, kind: str, actions: Any = None) -> bool:
    return record(text, kind=kind, actions=actions).ok


def _same_day_key(kind: str, text: str) -> str:
    """A retry lands on the same Feed row instead of a copy."""
    import hashlib
    from datetime import date

    digest = hashlib.sha1(f"{kind}|{text}".encode("utf-8", "replace")).hexdigest()[:16]
    return f"op:{kind}:{date.today().isoformat()}:{digest}"


def publish(text: str, *, kind: str, telegram: str = "", keyboard: Any = None, actions: Any = None) -> Sent:
    """:func:`notify`, for a message that is edited or deleted later: the answer says where it is.

    *telegram* is what Telegram shows when that differs from *text*, which is what the Feed and
    every other channel get. A one-time code is written in the first and masked in the second.
    """
    from navig.messaging.notify_operator import notify_operator, resolve_operator_chat_id
    from navig.notify.publish import publish_sync, split_title

    title, body = split_title(text)
    buttons = {"keyboard": keyboard} if keyboard else {}
    done = publish_sync(
        kind, title, body, telegram=lambda: notify_operator(telegram or text, **buttons),
        actions=actions, dedupe=_same_day_key(kind, text),
    )
    feed_id = str(done.get("feed_id") or "")
    sent = next((c for c in done.get("channels") or [] if c["channel"] == "telegram"), None)
    # Telegram was asked for and refused: the caller retries. No chat set up: the Feed has it.
    ok = bool(sent["ok"]) if sent and (sent["ok"] or resolve_operator_chat_id()) else bool(feed_id)
    where = done.get("telegram") or {}
    return Sent(ok, feed_id, int(where.get("chat_id") or 0), int(where.get("message_id") or 0))


def revise(feed_id: str, text: str, *, keyboard: Any = None, actions: Any = None, telegram: bool = True) -> bool:
    """Rewrite a message already sent: its Telegram copy, silently, then its Feed row.

    False when there is nothing to rewrite any more (the operator closed or deleted it).
    """
    from navig.notify import feed, telegram_sync
    from navig.notify.publish import split_title

    row = feed.get(feed_id)
    if row is None:
        return False
    if telegram and telegram_sync.copies(row) and not telegram_sync.edit_copy(row, text, keyboard=keyboard):
        return False
    title, body = split_title(text)
    return bool(feed.revise(feed_id, title, body, data={"actions": actions or []}))


def notify(text: str, *, kind: str, card: Any = None, keyboard: Any = None, actions: Any = None) -> bool:
    from navig.messaging.notify_operator import notify_operator

    base: dict[str, Any] = {"keyboard": keyboard} if keyboard else {}
    attempts: list[dict[str, Any]] = []
    if actions:
        attempts.append({**base, "kind": kind, "actions": actions, **({"card": card} if card is not None else {})})
    if card is not None:
        attempts.append({**base, "card": card, "kind": kind})
    attempts.append({**base, "kind": kind})
    if card is not None:
        attempts.append({**base, "card": card})
    attempts.append(base)
    for extra in attempts:
        try:
            return bool(notify_operator(text, **extra))
        except TypeError:  # a core that predates this parameter
            continue
    return False
