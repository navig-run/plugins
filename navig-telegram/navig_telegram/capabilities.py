"""Capability probe: which Telegram identities NAVIG can act as (``navig.capabilities``).

Three identities exist here, and they fail differently:

* the **bot** — whatever ``resolve_telegram_bot_token()`` resolves (vault, legacy store,
  environment, ``~/.navig/.env``, then ``telegram.bot_token``), the identity used for the
  operator's own chat;
* the **user client** — an MTProto StringSession in the vault, used to post as a person;
* **identities stored in config** — ``telegram.user.accounts`` holds names with their own
  session files; they are reported as a note, because on this version the manager CLI
  drives the main identity.

Reported from stored state only (no network, no ``getMe``): a probe runs inside
``initialize`` and must never wait on Telegram. Only presence is returned — never a token,
an ``api_hash``, a session string or a session path.

A stored-but-switched-off identity is **connected with a note**, never ``missing``: calling
it missing sent the operator back through setup for an account that already exists.

What a config toggle does NOT do is worth stating here, because the first version of this
probe got it wrong: ``telegram.enabled`` starts no bot (``navig bot``/the daemon does, and
``navig/commands/gateway.py`` gates on the token alone), and ``telegram.user.enabled`` has no
reader at all in this version — the CLI and the outreach accounts open the session per
invocation, so neither flag changes what NAVIG can do. The probe therefore recommends
the command that actually starts something, and reports the flags as notes.
"""

from __future__ import annotations

import os
from typing import Any


def probe() -> dict[str, Any]:
    from navig.telegram import config as tg

    reason = tg.vault_unavailable_reason()
    if reason:
        # A vault that cannot be read is not "never configured": say which one it is.
        return {
            "accounts": [{"provider": "telegram", "id": "user", "state": "unknown",
                          "next_step": "install the navig-vault plugin, then re-run"}],
            "notes": ["stored Telegram credentials could not be read: " + reason[:100]],
        }

    result: dict[str, Any] = {"accounts": [_bot_identity(), _user_identity(tg)]}
    notes = [*_bot_notes(), *_toggle_notes(tg), *_identity_notes()]
    if notes:
        result["notes"] = notes
    return result


# ── the bot ──────────────────────────────────────────────────────────────────


def _bot_identity() -> dict[str, Any]:
    """The bot: resolved the one way every other caller resolves it. Never its token."""
    if not _bot_token_present():
        return {
            "provider": "telegram-bot",
            "id": "bot",
            "label": "bot",
            "state": "missing",
            "next_step": "navig config set telegram.bot_token <token>",
        }
    # A stored token is the whole requirement: `navig bot` starts polling with it. Reporting
    # "missing" here was the original defect; inventing a config gate for the poller was the
    # second one — no core path reads `telegram.enabled` to start the bot.
    return {
        "provider": "telegram-bot",
        "id": "bot",
        "label": "bot",
        "state": "connected",
        "next_step": "navig bot --gateway",
    }


def _bot_token_present() -> bool:
    """Presence only — mirrors ``navig.messaging.secrets.resolve_telegram_bot_token``."""
    try:
        from navig.messaging.secrets import resolve_telegram_bot_token

        return bool((resolve_telegram_bot_token() or "").strip())
    except Exception:  # noqa: BLE001 — a probe must never raise into initialize
        return False


def _bot_notes() -> list[str]:
    """Say what the token buys, and what it does not: sending versus answering."""
    if not _bot_token_present():
        return []
    return [
        "the bot can send as soon as its token is stored, but it answers inbound messages "
        "only while something runs it (`navig bot --gateway`, or a daemon that starts it)"
    ]


# ── the user client ──────────────────────────────────────────────────────────


def _user_identity(tg: Any) -> dict[str, Any]:
    """The MTProto user client: api credentials, then a logged-in session."""
    if not tg.have_api_credentials():
        return {
            "provider": "telegram",
            "id": "user",
            "label": "user client",
            "state": "missing",
            "next_step": "navig telegram setup",
        }
    if not tg.is_logged_in():
        return {
            "provider": "telegram",
            "id": "user",
            "label": "user client",
            "state": "missing",
            "next_step": "navig telegram login",
        }
    # Credentials plus a session are the whole requirement: every user-client command opens
    # the session itself. `telegram.user.enabled` is reported below as a note, not as a gate.
    return {
        "provider": "telegram",
        "id": "user",
        "label": "user client",
        "state": "connected",
        "next_step": "navig telegram dialogs",
    }


def _toggle_notes(tg: Any) -> list[str]:
    """Explain the flags that look like switches and are not."""
    notes: list[str] = []
    try:
        if not tg.is_enabled():
            notes.append(
                "telegram.user.enabled is off — no command in this version reads it; the "
                "user-client commands open the session per invocation and work without it"
            )
    except Exception:  # noqa: BLE001
        pass
    return notes


# ── identities stored in config ──────────────────────────────────────────────


def _identity_notes() -> list[str]:
    """One note about ``telegram.user.accounts`` — names and readiness, never paths."""
    accounts = _stored_accounts()
    if not accounts:
        return []
    ready = sum(1 for row in accounts.values() if _session_file_present(row))
    names = ", ".join(sorted(accounts)[:8])
    more = "" if len(accounts) <= 8 else f" and {len(accounts) - 8} more"
    return [
        f"{len(accounts)} Telegram identity(ies) are stored in config ({names}{more}); "
        f"{ready} of them have an on-disk session file."
    ]


def _stored_accounts() -> dict[str, dict[str, Any]]:
    try:
        from navig.core import Config

        raw = Config().get("telegram.user.accounts", {})
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(name): row for name, row in raw.items() if isinstance(row, dict)}


def _session_file_present(row: dict[str, Any]) -> bool:
    path = str(row.get("session_file") or "").strip()
    if not path:
        return False
    try:
        return os.path.exists(os.path.expanduser(path))
    except OSError:
        return False
