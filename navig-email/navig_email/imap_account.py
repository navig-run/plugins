"""Gmail app passwords for the IMAP backend — several mailboxes in one encrypted vault item.

The vault keeps **one credential per provider**, so the accounts live together inside it:

.. code-block:: json

    {"default": "work@example.com",
     "accounts": {"work@example.com": "<app password>", "private@example.com": "<app password>"}}

That is an implementation detail of this module: callers ask for ``accounts()``,
``load(account)`` or ``set_default(account)`` and never see the map. The legacy layout —
``{"user": ..., "password": ...}`` from a single-account install — is still read, and is
migrated on the next save.

One of the addresses is the default (used when no ``--account`` is given). For scripts and
CI, ``NAVIG_EMAIL_IMAP_USER`` / ``NAVIG_EMAIL_IMAP_PASSWORD`` win for that address.

Never logs or prints a password; listing accounts reads only addresses.
"""

from __future__ import annotations

import os
from typing import Any

PROVIDER = "gmail_imap"
ENV_USER, ENV_PASSWORD = "NAVIG_EMAIL_IMAP_USER", "NAVIG_EMAIL_IMAP_PASSWORD"
LABEL = "Gmail app passwords (IMAP)"


def _vault() -> Any:
    from navig_vault.core import get_vault

    return get_vault()


def _env() -> tuple[str, str]:
    return (
        os.environ.get(ENV_USER, "").strip(),
        os.environ.get(ENV_PASSWORD, "").replace(" ", "").strip(),
    )


def _clean(password: str) -> str:
    # Google shows app passwords in four groups; the spaces are display only.
    return str(password or "").replace(" ", "").strip()


def _read() -> tuple[Any, dict[str, Any]]:
    """``(credential, data)`` with the legacy single-account layout normalized."""
    try:
        credential = _vault().get(PROVIDER, caller="navig-email.imap")
    except Exception:  # noqa: BLE001 — no vault / locked vault = no accounts
        return None, {"default": "", "accounts": {}}
    data = getattr(credential, "data", None) or {}
    stored = data.get("accounts")
    if isinstance(stored, dict):
        return credential, {
            "default": str(data.get("default") or ""),
            "accounts": {str(k): _clean(v) for k, v in stored.items() if k and v},
        }
    user = str(data.get("user") or "").strip()
    password = _clean(data.get("password") or "")
    if user and password:
        return credential, {"default": user, "accounts": {user: password}}
    return credential, {"default": "", "accounts": {}}


def _write(credential: Any, data: dict[str, Any]) -> None:
    vault = _vault()
    if credential is not None:
        vault.update(credential.id, data=data, label=LABEL)
    else:
        vault.add(
            provider=PROVIDER,
            credential_type="email",
            data=data,
            label=LABEL,
            metadata={"description": "Gmail app passwords for navig-email's IMAP mode"},
        )


def _ordered(data: dict[str, Any]) -> list[str]:
    addresses = list(data.get("accounts") or {})
    default = str(data.get("default") or "")
    if default and default in addresses:
        return [default] + [a for a in addresses if a != default]
    return addresses


def accounts() -> list[str]:
    """Every stored mailbox address, default first (no passwords in the result)."""
    _credential, data = _read()
    out = _ordered(data)
    env_user, env_password = _env()
    if env_user and env_password and env_user.lower() not in [a.lower() for a in out]:
        out.insert(0, env_user)
    return out


def load(account: str | None = None) -> tuple[str, str] | None:
    """``(user, app_password)`` for *account* (or the default), ``None`` when absent."""
    env_user, env_password = _env()
    if env_user and env_password and (account is None or account.strip().lower() == env_user.lower()):
        return env_user, env_password
    _credential, data = _read()
    stored = {str(k).lower(): (k, v) for k, v in (data.get("accounts") or {}).items()}
    if account:
        found = stored.get(account.strip().lower())
        return (found[0], found[1]) if found else None
    default = str(data.get("default") or "")
    found = stored.get(default.lower())
    if found is None and stored:
        found = next(iter(stored.values()))
    return found if found is not None else None


def default_account() -> str:
    """The address a command with no ``--account`` uses (``""`` when none)."""
    creds = load()
    return creds[0] if creds else ""


def save(user: str, password: str, *, make_default: bool = False) -> None:
    """Add or update one mailbox. The first saved (or explicitly chosen) one is the default."""
    address = user.strip()
    if not address or "@" not in address:
        raise ValueError("a mailbox address is required")
    credential, data = _read()
    secret = _clean(password)
    accounts_map = dict(data.get("accounts") or {})
    # Match case-insensitively so the same box is not stored twice under two spellings.
    for existing in list(accounts_map):
        if existing.lower() == address.lower():
            accounts_map.pop(existing)
            address = existing
            break
    accounts_map[address] = secret
    default = str(data.get("default") or "")
    if not default or make_default:
        default = address
    _write(credential, {"default": default, "accounts": accounts_map})


def set_default(user: str) -> bool:
    """Mark *user* as the account commands use when none is named."""
    target = user.strip().lower()
    if not target:
        return False
    credential, data = _read()
    stored = {str(k).lower(): k for k in (data.get("accounts") or {})}
    if target not in stored:
        return False
    _write(credential, {"default": stored[target], "accounts": dict(data.get("accounts") or {})})
    return True


def remove(account: str | None = None) -> int:
    """Forget one mailbox (or the default). Returns how many were removed."""
    credential, data = _read()
    accounts_map = dict(data.get("accounts") or {})
    if account:
        target = account.strip().lower()
        matches = [k for k in accounts_map if k.lower() == target]
    else:
        default = str(data.get("default") or "")
        matches = [k for k in accounts_map if k.lower() == default.lower()] or list(accounts_map)[:1]
    if not matches:
        return 0
    for key in matches:
        accounts_map.pop(key, None)
    default = str(data.get("default") or "")
    if default in matches:
        default = next(iter(accounts_map), "")
    _write(credential, {"default": default, "accounts": accounts_map})
    return len(matches)


def source(account: str | None = None) -> str:
    """Where the credentials come from: ``env`` | ``vault`` | ``""``."""
    env_user, env_password = _env()
    if env_user and env_password and (account is None or account.strip().lower() == env_user.lower()):
        return "env"
    return "vault" if load(account) else ""


def backend(account: str | None = None) -> Any:
    """A ``GmailImap`` for *account* (or the default), ``None`` when not configured."""
    creds = load(account)
    if not creds:
        return None
    from navig_email.imap import GmailImap

    return GmailImap(*creds)
