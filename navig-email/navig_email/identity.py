"""Which person is this mail for? Address → identity, so one forwarded copy says whose it is.

Everything is forwarded to every mailbox, so the **recipient** is the only reliable signal of
intent: mail addressed to the company address is company mail even when it arrives in the
money box. The map lives in the space config and is deliberately dumb data:

.. code-block:: yaml

    mailroom:
      identities:
        company:  {addresses: [work@example.com, studio@example.com]}
        private:  {addresses: [private@example.com]}
        medical:  {addresses: [private@example.com]}
        dev:      {addresses: [dev@example.com]}
        money:    {addresses: [money@example.com]}
        priority: {addresses: [priority@example.com]}

Resolution order: any known address in ``To``/``Cc``/``Delivered-To`` → the account the mail
was read from (exact address, then domain) → ``""`` (unclassified). Several identities may
share an address (private + medical on one box); the first declared wins for the *label*, all
matches are reported so a rule can still ask "is this medical?".
"""

from __future__ import annotations

import re
from typing import Any

DEFAULT_IDENTITY = ""


def mapping(paths: Any) -> dict[str, list[str]]:
    """``identity → [addresses]`` from ``mailroom.identities`` (empty when unset)."""
    block = (paths.config.get("mailroom") or {}).get("identities") or {}
    if not isinstance(block, dict):
        return {}
    out: dict[str, list[str]] = {}
    for name, spec in block.items():
        if not isinstance(spec, dict):
            continue
        addresses = spec.get("addresses") or []
        if isinstance(addresses, str):
            addresses = [addresses]
        clean = [str(a).strip().lower() for a in addresses if str(a).strip()]
        if clean:
            out[str(name).strip()] = clean
    return out


def addresses_for(paths: Any, identity: str) -> list[str]:
    return list(mapping(paths).get(identity, []))


def _recipients(msg: dict[str, Any]) -> list[str]:
    raw: list[str] = []
    for key in ("to", "cc"):
        raw.extend(str(msg.get(key) or "").replace(",", " ").split())
    headers = msg.get("headers") or {}
    if isinstance(headers, dict):
        for key in ("delivered-to", "x-original-to", "envelope-to"):
            raw.extend(str(headers.get(key) or "").replace(",", " ").split())
    out: list[str] = []
    for part in raw:
        address = part.strip("<>;,.").lower()
        if "@" in address and address not in out:
            out.append(address)
    return out


def for_message(msg: dict[str, Any], *, paths: Any, account: str = "") -> list[str]:
    """Every identity the message is plausibly for, most specific first."""
    table = mapping(paths)
    found: list[str] = []
    recipients = _recipients(msg)
    for identity, addresses in table.items():
        if any(address in recipients for address in addresses):
            found.append(identity)
    if found:
        return found
    # Forwarded mail can lose the original To:; the read account is the next best signal.
    acct = (account or "").strip().lower()
    if acct:
        for identity, addresses in table.items():
            if acct in addresses:
                found.append(identity)
    return found


def primary(msg: dict[str, Any], *, paths: Any, account: str = "") -> str:
    """The one identity a notification should show (or ``""``)."""
    found = for_message(msg, paths=paths, account=account)
    return found[0] if found else DEFAULT_IDENTITY


def label_for(paths: Any, identity: str) -> str:
    """Human label for *identity*: ``mailroom.identities.<name>.label`` or the name itself."""
    block = (paths.config.get("mailroom") or {}).get("identities") or {}
    spec = block.get(identity) if isinstance(block, dict) else None
    if isinstance(spec, dict) and str(spec.get("label") or "").strip():
        return str(spec["label"]).strip()
    return identity


def normalise(name: str) -> str:
    """A stable, human-typable identity key."""
    return re.sub(r"[^a-z0-9_-]+", "-", str(name or "").strip().lower()).strip("-")
