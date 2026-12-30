"""Capability probe: which Telegram outreach accounts NAVIG can post as (``navig.capabilities``).

An outreach account is usable only when three independent things line up:

* it is **enabled** in the registry,
* **credentials** resolve — the account's own ``api_id``/``api_hash``, else the vault, else
  ``NAVIG_TG_API_ID``/``NAVIG_TG_API_HASH`` (``telegram_outreach.resolve_credentials``),
* a **session** exists — the account's ``session_path`` file, or the vault session when the
  account names no file (``telegram_outreach._build_client`` falls back to the vault).

The first version of this probe called any row with ``enabled: true`` "connected", so a row
whose session file was gone would still be advertised as ready to post. The registry is read
as JSON on purpose: ``load_config()`` creates the file on first use and a probe must never
write. Presence only — never a session path, an ``api_hash`` or a credential value.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def probe() -> dict[str, Any]:
    from navig_distribution import telegram_outreach as outreach

    rows, note = _read_registry(outreach)
    accounts: list[dict[str, Any]] = []
    not_ready: list[str] = []

    for row in rows:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        state, reason, next_step = _row_state(outreach, row)
        accounts.append({
            "provider": "telegram-outreach",
            "id": name,
            "label": name,
            "state": state,
            "next_step": next_step,
        })
        if reason:
            not_ready.append(f"{name} — {reason}")

    if not accounts:
        # No registry row is not "cannot post": with no account, outreach drives the vault
        # session, so report the identity it would actually use.
        state, reason, next_step = _vault_default_state()
        accounts.append({
            "provider": "telegram-outreach",
            "id": "vault",
            "label": "vault session (default)",
            "state": state,
            "next_step": next_step,
        })
        if reason:
            not_ready.append(f"vault — {reason}")

    result: dict[str, Any] = {"accounts": accounts}
    notes = [note] if note else []
    if not_ready:
        notes.append("not ready to post: " + "; ".join(not_ready))
    if notes:
        result["notes"] = notes
    return result


# ── readiness ────────────────────────────────────────────────────────────────


def _row_state(outreach: Any, row: dict[str, Any]) -> tuple[str, str, str]:
    """(state, why-not, next step) for one registry row."""
    name = str(row.get("name") or "").strip()
    if row.get("enabled", True) is False:
        return (
            "missing",
            "disabled in the registry",
            f"navig distribution telegram accounts --enable {name}",
        )

    has_credentials = _credentials_present(outreach, row)
    session_path = str(row.get("session_path") or "").strip()
    if session_path:
        session_ok = _file_present(session_path)
        session_reason = "the configured session file is not on disk"
        session_fix = (
            f"navig distribution telegram accounts --add {name} "
            "--session-path <logged-in .session>"
        )
    else:
        session_ok = _vault_session_present()
        session_reason = "the vault session is not logged in"
        session_fix = "navig telegram login"

    if has_credentials and session_ok:
        return "connected", "", "navig distribution telegram status"

    reasons: list[str] = []
    if not has_credentials:
        reasons.append("no api_id/api_hash in the account, the vault or the environment")
    if not session_ok:
        reasons.append(session_reason)
    fix = (
        f"navig distribution telegram accounts --add {name} --api-id <id> --api-hash <hash>"
        if not has_credentials
        else session_fix
    )
    return "missing", ", ".join(reasons), fix


def _vault_default_state() -> tuple[str, str, str]:
    if _vault_session_present():
        return "connected", "", "navig distribution telegram status"
    return "missing", "the vault session is not logged in", "navig telegram login"


def _credentials_present(outreach: Any, row: dict[str, Any]) -> bool:
    try:
        resolved = outreach.resolve_credentials(row) or {}
    except Exception:  # noqa: BLE001 — a probe must never raise into initialize
        return False
    return bool(resolved.get("source"))


def _vault_session_present() -> bool:
    try:
        from navig.telegram import config as tg

        return bool(tg.is_logged_in())
    except Exception:  # noqa: BLE001
        return False


def _file_present(path: str) -> bool:
    try:
        return os.path.exists(os.path.expanduser(path))
    except OSError:
        return False


# ── the registry, read without side effects ─────────────────────────────────


def _read_registry(outreach: Any) -> tuple[list[dict[str, Any]], str]:
    try:
        target = Path(outreach.config_path())
    except Exception:  # noqa: BLE001
        return [], "the outreach registry path could not be resolved"
    try:
        raw = json.loads(target.read_text(encoding="utf-8") or "{}")
    except FileNotFoundError:
        return [], ""
    except (OSError, ValueError):
        return [], f"the outreach registry ({target.name}) could not be read"
    rows = raw.get("accounts") if isinstance(raw, dict) else None
    if isinstance(rows, dict):
        rows = list(rows.values())
    if not isinstance(rows, list):
        return [], f"the outreach registry ({target.name}) has no account list"
    return [row for row in rows if isinstance(row, dict)], ""
