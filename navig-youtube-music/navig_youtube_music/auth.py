"""Pair NAVIG with the app's local API and keep the token in NAVIG's vault.

The app's own authorization model (verified in the installed 1.8.4-rc.0 build):

1. ``POST /auth/requestcode {appId, appName, appVersion}`` → ``{"code": "ABC123"}`` (60 s TTL,
   ``appId`` 2–32 alphanumerics, ``appName`` 2–48 chars, ``appVersion`` semver).
2. ``POST /auth/request {appId, code}`` blocks up to 30 s while the app opens
   *Settings → API & Integrations → Authentication* and shows the pending client with an
   ``Allow`` / ``Deny`` pair.
3. On approval the app returns an encrypted, app-bound ``token``; it is persisted by the app
   (``ytm-auth.ytm``) and stays valid across restarts until revoked.

NAVIG must not make that authorization decision for the operator, so the default flow asks
the operator to press **Allow**. ``attach --approve`` is the explicit opt-in that lets the
plugin click the app's own Allow button over CDP — the human still asked for it on the
command line, and the app still records the client.

The token never appears in output, logs or exports; :func:`navig_youtube_music.envelope.redact`
is the second line of defence.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

from .errors import (
    API_UNREACHABLE,
    AUTH_DENIED,
    AUTH_TIMEOUT,
    INVALID_INPUT,
    MusicError,
    VAULT_UNAVAILABLE,
)

#: Vault provider label. One install → one paired client (the app enforces appId uniqueness).
VAULT_PROVIDER = "youtube-music"

#: Explicit override for automation (never printed). Useful in CI and for a read-only probe.
TOKEN_ENV = "NAVIG_YOUTUBE_MUSIC_TOKEN"

#: The client identity the app displays to the operator when asking for approval.
CLIENT_APP_ID = "navig"
CLIENT_APP_NAME = "NAVIG"


@dataclass(frozen=True)
class TokenStatus:
    source: str  # "vault" | "env" | ""
    present: bool
    hint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"present": self.present, "source": self.source, "hint": self.hint}


def token_status() -> TokenStatus:
    env_token = os.environ.get(TOKEN_ENV, "").strip()
    if env_token:
        return TokenStatus(source="env", present=True)
    token = load_token()
    if token:
        return TokenStatus(source="vault", present=True)
    return TokenStatus(
        source="",
        present=False,
        hint="Run `navig music attach` and press Allow in the app's Authentication settings.",
    )


def _vault():
    """NAVIG's vault engine (a standalone library, also installed with navig)."""
    try:
        from navig_vault.core import get_vault  # noqa: PLC0415 - optional in a bare env
    except ImportError as exc:  # pragma: no cover - navig-vault is a declared dependency
        raise MusicError(
            VAULT_UNAVAILABLE,
            "NAVIG vault is not available, so the API token cannot be stored safely",
            "Install it with: pip install navig-vault",
        ) from exc
    try:
        return get_vault()
    except Exception as exc:  # noqa: BLE001 - locked/broken vault must not crash the CLI
        raise MusicError(
            VAULT_UNAVAILABLE,
            f"NAVIG vault could not be opened: {exc}",
            "Check the vault with `navig vault status`; unlock/repair it, then retry.",
        ) from exc


def load_token() -> str:
    """The paired token: environment override first, then the vault. Never logged."""
    env_token = os.environ.get(TOKEN_ENV, "").strip()
    if env_token:
        return env_token
    try:
        vault = _vault()
        credential = vault.get(VAULT_PROVIDER, caller="navig-youtube-music")
    except MusicError:
        return ""
    if credential is None:
        return ""
    data = getattr(credential, "data", None) or {}
    return str(data.get("value") or data.get("token") or "").strip()


def save_token(token: str, *, app_version: str = "") -> None:
    """Store (or replace) the paired token in the vault. The value is never returned."""
    value = (token or "").strip()
    if not value:
        raise MusicError(INVALID_INPUT, "refusing to store an empty API token")
    vault = _vault()
    data = {"value": value}
    metadata = {
        "description": "Local API client token for the YouTube Music desktop app",
        "app_id": CLIENT_APP_ID,
        "app_version": app_version,
    }
    existing = vault.get(VAULT_PROVIDER, caller="navig-youtube-music")
    try:
        if existing is not None:
            vault.update(existing.id, data=data)
        else:
            vault.add(
                provider=VAULT_PROVIDER,
                credential_type="token",
                data=data,
                metadata=metadata,
            )
    except Exception as exc:  # noqa: BLE001 - vault write failures are explicit
        raise MusicError(
            VAULT_UNAVAILABLE,
            f"could not store the API token in NAVIG vault: {exc}",
            "Unlock the vault and retry `navig music attach`.",
        ) from exc


def forget_token() -> bool:
    """Remove the stored token (the app-side client remains; revoke it in the app too)."""
    token = load_token()
    if not token:
        return False
    vault = _vault()
    existing = vault.get(VAULT_PROVIDER, caller="navig-youtube-music")
    if existing is None:
        return False
    try:
        return bool(vault.delete(existing.id))
    except Exception as exc:  # noqa: BLE001
        raise MusicError(VAULT_UNAVAILABLE, f"could not remove the token: {exc}") from exc


def pair(
    api,
    *,
    app_version: str = "",
    on_code: Callable[[str], None] | None = None,
    timeout: float = 40.0,
) -> str:
    """Run the app's pairing flow; return the token (and store it in the vault).

    ``on_code`` receives the pairing code so the CLI can tell the operator what to compare;
    the code is not a secret (the app shows the same one) but it is short-lived.
    """
    version = app_version or "1.0.0"
    try:
        code = api.auth_request_code(CLIENT_APP_ID, CLIENT_APP_NAME, version)
    except MusicError:
        raise
    if on_code is not None:
        on_code(code)
    try:
        token = api.auth_request(CLIENT_APP_ID, code, timeout=timeout)
    except MusicError as exc:
        if exc.code == "TIMEOUT" or "timed out" in exc.message.lower():
            raise MusicError(
                AUTH_TIMEOUT,
                "the app did not receive an approval in time",
                "Run `navig music attach` again and press Allow in the app window that opens "
                "(Settings → API & Integrations → Authentication).",
            ) from exc
        if exc.code == "API_FORBIDDEN":
            raise MusicError(
                AUTH_DENIED,
                "the app denied the pairing request",
                "Run `navig music attach` again and press Allow (Deny revokes the request).",
            ) from exc
        raise
    save_token(token, app_version=version)
    return token


def api_requires_auth(api) -> bool:
    """Does the running app demand a token? (Root doc; no token needed to read it.)"""
    try:
        info = api.root()
    except MusicError as exc:
        if exc.code == API_UNREACHABLE:
            raise
        return False
    return bool((info or {}).get("authRequired", False))
