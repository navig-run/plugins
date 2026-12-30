"""A one-time code as a notification: whose code it is, the code, and until when it works.

    🔑 Impôts · 482913
    ⏳ Valid until 00:40
    ✉️ box@example.com

The code is what the reader came for, so it is in the message (and in the phone's preview), with a
button that copies it. It does not stay there: the message is deleted when the code runs out
(:func:`expire`), and every other place it is recorded, the NAVIG OS Feed and channels such as
Pushover included, only gets the masked form.

The code stays masked in Telegram as well when the sender failed authentication, when the message
would not go to the operator's own private chat, or when this navig cannot delete it afterwards.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger("navig_email")

#: Assumed when the email does not say how long its code works.
DEFAULT_LIFE = timedelta(minutes=30)
#: The message stays at least this long: the mail may arrive minutes after it was sent.
MIN_SHOWN = timedelta(minutes=10)
MAX_LIFE = timedelta(hours=24)
#: The button-store action that remembers which message to delete, and when.
EXPIRE = "otp.expire"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def valid_until(item: dict[str, Any]) -> tuple[datetime, bool]:
    """``(moment, stated)``: when the code runs out, and whether the email says so."""
    from navig_email.otp.regexes import expiry_minutes

    try:
        sent = datetime.fromisoformat(str(item.get("date") or "").replace("Z", "+00:00"))
        sent = sent if sent.tzinfo else sent.replace(tzinfo=timezone.utc)
    except ValueError:
        sent = _now()
    minutes = expiry_minutes(str(item.get("body") or item.get("snippet") or ""))
    life = min(timedelta(minutes=minutes), MAX_LIFE) if minutes else DEFAULT_LIFE
    return sent + life, bool(minutes)


def may_show(item: dict[str, Any]) -> bool:
    """Whether the full code may be written into the Telegram message."""
    if not item.get("code") or item.get("auth") == "fail":
        return False
    try:
        from navig.messaging.notify_operator import resolve_operator_chat_id
        from navig.notify.publish import publish_sync  # noqa: F401 — records the masked copy
        from navig.notify.telegram_sync import delete_copy  # noqa: F401 — takes the message away again
    except ImportError:
        return False
    # Group and channel ids are negative: a code is only ever written in a private chat.
    return str(resolve_operator_chat_id() or "").isdigit()


def text(item: dict[str, Any], *, full: bool) -> str:
    """The message (Telegram HTML). *full* writes the code itself, otherwise its last digits."""
    from navig_email import ask
    from navig_email._compat import escape_html as esc
    from navig_email.event import t
    from navig_email.otp.regexes import mask_code

    name = esc(ask.service(str(item.get("from") or ""))[0])
    code = str(item.get("code") or "")
    if not code:
        lines = [f"🔑 <b>{name}</b>: {esc(t('code_link'))}"]
    else:
        lines = [f"🔑 <b>{name}</b> · <code>{esc(code if full else mask_code(code))}</code>"]
        until, stated = valid_until(item)
        if stated:
            clock = f"{until.astimezone():%H:%M}"
            lines.append(f"⏳ {esc(t('code_until' if until > _now() else 'code_over', until=clock))}")
    if item.get("auth") == "fail":
        lines.append(f"⚠️ {esc(t('ask_unverified'))}")
    where = " · ".join(str(p) for p in (
        item.get("identity_label") or item.get("identity"), item.get("mailbox")) if p)
    if where:
        lines.append(f"<i>✉️ {esc(where)}</i>")
    return "\n".join(lines)


def buttons(item: dict[str, Any], *, full: bool) -> list[list[dict[str, Any]]] | None:
    from navig_email import tg
    from navig_email.event import t
    from navig_email.plugin import buttons_supported

    if not buttons_supported():
        return None
    code = str(item.get("code") or "")
    first: list[dict[str, Any]] = []
    if code and full:
        first.append({"text": t("btn_copy"), "copy_text": {"text": code}})
    elif code:
        first.append(tg.button(t("btn_show_code"), tg.REVEAL, {"code": code}, ttl=tg.REVEAL_TTL))
    if item.get("id"):
        first.append(tg.button(t("btn_done"), "em.close", {}))
    url = str(item.get("url") or "")
    return [row for row in (first, [{"text": t("btn_open"), "url": url}] if url else []) if row] or None


def deliver(item: dict[str, Any], *, kind: str = "mail_otp") -> bool:
    """Announce one code (or sign-in link) mail."""
    from navig_email import message_actions, notify_compat

    full = may_show(item)
    masked = text(item, full=False)
    actions = message_actions.feed_actions([item])
    if not full:
        return notify_compat.notify(masked, kind=kind, keyboard=buttons(item, full=False), actions=actions)
    sent = notify_compat.publish(
        masked, kind=kind, telegram=text(item, full=True), keyboard=buttons(item, full=True), actions=actions)
    if sent.message_id:
        remember(sent, max(valid_until(item)[0], _now() + MIN_SHOWN))
    return sent.ok


def remember(sent: Any, until: datetime) -> None:
    """Delete the message *sent* reports once *until* has passed."""
    from navig_email import tg

    tg.make(EXPIRE, {"chat": sent.chat_id, "message": sent.message_id, "feed": sent.feed_id}, ttl=until - _now())


def expire(store: Any = None) -> int:
    """Delete every message whose code ran out. Runs on each watcher pass; a failure is retried."""
    from navig_email import tg
    from navig_email.store import get_store

    s = store or get_store()
    due = s._read_all("SELECT token, args_json FROM cb_tokens WHERE action = ? AND expires_at < ? AND args_json != '{}'",
                  (EXPIRE, tg._iso(_now())))
    gone = 0
    for row in due:
        args = json.loads(row["args_json"])
        try:
            from navig.notify import feed
            from navig.notify.telegram_sync import delete_copy

            copy = {"data": {"_tg": {"chat_id": args["chat"], "message_id": args["message"]}}}
            if delete_copy(copy) == "failed":
                continue
            if args.get("feed"):
                feed.mark_read(args["feed"])  # an expired code is nothing to come back to
        except Exception:  # noqa: BLE001 — tried again on the next pass
            logger.debug("code message not deleted", exc_info=True)
            continue
        s._write("UPDATE cb_tokens SET args_json = '{}' WHERE token = ?", (row["token"],))
        gone += 1
    return gone


__all__ = ["EXPIRE", "buttons", "deliver", "expire", "may_show", "remember", "text", "valid_until"]
