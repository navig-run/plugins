"""Capability probe: which mailboxes NAVIG can read and send from (``navig.capabilities``).

Lists linked account addresses (Gmail OAuth + the IMAP account); never a password.
"""

from __future__ import annotations

from typing import Any


def probe() -> dict[str, Any]:
    from navig_email.account import linked_accounts

    addresses = linked_accounts()
    if not addresses:
        return {"accounts": [{"provider": "email", "state": "missing",
                              "next_step": "navig email imap connect <address>"}]}
    return {"accounts": [
        {"provider": "email", "id": address, "label": address, "state": "connected",
         "next_step": f"navig email --account {address} brief"}
        for address in addresses
    ]}
