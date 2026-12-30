"""Who a request acts for — resolved on the brain, never read from a payload.

A NAVIG brain has ONE owner today. That is stated plainly here rather than dressed up as
multi-user support: every authenticated request resolves to the principal :data:`OWNER`, or
to nothing. "Nothing" is the important half — an identity this brain has not bound (a second
Telegram user who merely passed the bot's allowlist, a deck request that is not the
operator's, any group chat) is refused. It is never shown the owner's calendar, and no
calendar is created for it.

The store still scopes every row by principal, so the day a brain binds more than one
identity, isolation is a property of the queries rather than a new feature.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["OWNER", "operator_private_chat", "principal_for_cli", "principal_for_deck", "principal_for_telegram"]

OWNER = "owner"


def _operator_id() -> int | None:
    try:
        from navig.messaging.notify_operator import resolve_operator_chat_id  # noqa: PLC0415

        raw = resolve_operator_chat_id()
        return int(str(raw).strip()) if raw else None
    except Exception:  # noqa: BLE001 - unresolvable means "nobody", which fails closed
        return None


def principal_for_cli() -> str:
    """The person at the keyboard of this machine's own shell."""
    return OWNER


def principal_for_deck(request: Any) -> str | None:
    """The owner for a local desktop / linked-brain request, or for the operator's own
    Mini App session; ``None`` for anyone else the deck let through.

    The deck middleware has already authenticated the request and left two facts on it:
    ``deck_auth_local`` (the desktop, a bearer key, a linked brain's device) and
    ``deck_user_id`` (a Telegram Mini App user). A Mini App user must BE the operator —
    being on the deck's allowlist is not enough to read a private calendar, which is
    deliberately stricter than "anyone the deck admits".
    """
    try:
        if request.get("deck_auth_local"):
            return OWNER
        user_id = request.get("deck_user_id")
        if not user_id:
            return None
        operator = _operator_id()
        return OWNER if operator is not None and int(user_id) == operator else None
    except Exception:  # noqa: BLE001 - anything unreadable fails closed
        logger.debug("calendar: operator check failed", exc_info=True)
        return None


def principal_for_telegram(user_id: Any, chat_id: Any, *, is_group: bool = False) -> str | None:
    """The owner when THE OPERATOR writes in THEIR OWN private chat; ``None`` otherwise.

    Three conditions, all required: it is not a group, the sender is the operator, and the
    chat is the sender's private chat (in Telegram a private chat's id is the user's id).
    A press on a card that was forwarded into a group fails the first and the third.
    """
    if is_group:
        return None
    try:
        sender, chat = int(user_id), int(chat_id)
    except (TypeError, ValueError):
        return None
    operator = _operator_id()
    if operator is None or sender != operator or chat != sender or chat <= 0:
        return None
    return OWNER


def operator_private_chat() -> tuple[int | None, str]:
    """``(chat_id, "")`` for the owner's private chat, or ``(None, why)`` when a private
    destination cannot be guaranteed — the caller then sends nothing and says why.

    A negative id is a group or a channel. Calendar text is never sent to one, whatever the
    notification routing says.
    """
    operator = _operator_id()
    if operator is None:
        return None, "no Telegram account is linked to this brain"
    if operator <= 0:
        return None, "the linked Telegram destination is a group or channel, not a private chat"
    return operator, ""
