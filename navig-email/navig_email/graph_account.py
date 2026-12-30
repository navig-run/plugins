"""The Microsoft Graph account as a mailroom transport, on equal footing with IMAP.

``navig email graph connect`` runs the device-code flow once; from then on the account is
just another mailbox: ``account.connector()`` returns it when no Gmail/IMAP account is
configured, and the watch resolves codes from it with the same pipeline.

Interface parity is the point — this module is deliberately thin: vault lookups plus a
``backend()`` factory.
"""

from __future__ import annotations

from typing import Any

from . import graph_auth

PROVIDER = graph_auth.PROVIDER


def is_connected(account: str | None = None) -> bool:
    stored = graph_auth.load()
    if not stored.get("refresh_token"):
        return False
    if account is None:
        return True
    return stored.get("account", "").lower() == account.strip().lower()


def connected_email(account: str | None = None) -> str:
    stored = graph_auth.load()
    if not stored.get("refresh_token"):
        return ""
    email = stored.get("account", "")
    if account and email.lower() != account.strip().lower():
        return ""
    return email


def linked_accounts() -> list[str]:
    email = graph_auth.load().get("account", "")
    return [email] if email else []


def backend() -> Any:
    """A ``GraphMailbox`` for the connected account, or ``None``."""
    if not is_connected():
        return None
    from .graph import GraphMailbox

    return GraphMailbox()
