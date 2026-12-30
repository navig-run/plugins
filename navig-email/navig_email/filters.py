"""What a sender may interrupt you with: everything, the Feed only, or nothing.

Set from the notification itself (Telegram or NAVIG OS), stored in ``mailroom.db`` so the mail
watch and the daemon see one answer. It decides about the *notification* only: labels, rules and the
email are untouched. Codes, account-recovery and security mail ignore it, so a filter can never
hide a sign-in alert.
"""

from __future__ import annotations

from navig_email.messages import address

ALL, FEED, OFF = "all", "feed", "off"
MODES = (ALL, FEED, OFF)


def _key(sender: str) -> str:
    return f"mail.notify:{address(sender)}"


def mode(sender: str) -> str:
    from navig_email.store import get_store

    if "@" not in address(sender):
        return ALL
    found = get_store().meta_get(_key(sender), ALL)
    return found if found in MODES else ALL


def set_mode(sender: str, value: str) -> str:
    from navig_email.store import get_store

    if value not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    if "@" not in address(sender):
        raise ValueError("this email has no sender address")
    store = get_store()
    store.meta_set(_key(sender), value)
    store.audit("mail.filter", actor="user", ref=address(sender), summary=value)
    return value


__all__ = ["ALL", "FEED", "MODES", "OFF", "mode", "set_mode"]
