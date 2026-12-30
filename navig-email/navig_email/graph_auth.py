"""Microsoft identity for the Graph mailbox — device-code flow, no third-party SDK.

A local-first app cannot ask a user to paste a client secret, and Microsoft has retired
password auth for IMAP/SMTP. The delegated **device-code flow** is the right fit: the
operator registers one app (public client) once, and every connect after that is
"open this URL, type this code". The refresh token lives in the encrypted vault; access
tokens live in memory only.

Everything goes through :func:`_http_json`, which the tests inject, so the protocol is
testable without a tenant.

Registering the app (one time, needs the tenant's admin *or* a personal account):

1. https://entra.microsoft.com → Applications → App registrations → New registration.
2. Supported account types: *Accounts in any organizational directory and personal
   Microsoft accounts*.
3. Authentication → *Allow public client flows* = **Yes**.
4. API permissions → Microsoft Graph → Delegated → ``Mail.Read`` (+ ``offline_access``
   is granted implicitly) → Grant admin consent if the tenant requires it.
5. Copy the **Application (client) ID** — that is ``mailroom.graph.client_id``.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

AUTHORITY = "https://login.microsoftonline.com"
SCOPE = "offline_access Mail.Read"
PROVIDER = "graph_mail"

#: ``(method, url, headers, body) -> (status, payload)`` — the seam tests replace.
Transport = Callable[[str, str, dict[str, str], dict[str, Any] | None], tuple[int, dict[str, Any]]]


class GraphAuthError(RuntimeError):
    """The device flow or a token refresh failed in a way a user must fix."""


def _http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any] | None,
) -> tuple[int, dict[str, Any]]:
    data = urllib.parse.urlencode(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    for key, value in headers.items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 — fixed hosts
            return int(response.status), json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8") or "{}")
        except (ValueError, OSError):
            payload = {}
        return int(exc.code), payload


def _vault() -> Any:
    from navig_vault.core import get_vault

    return get_vault()


def load() -> dict[str, str]:
    """The stored Graph identity/refresh token, or ``{}`` (never raises)."""
    try:
        credential = _vault().get(PROVIDER, caller="navig-email.graph")
    except Exception:  # noqa: BLE001 — no vault / locked vault = not connected
        return {}
    data = getattr(credential, "data", None) or {}
    return {str(k): str(v) for k, v in data.items() if v}


def save(*, account: str, refresh_token: str, client_id: str, tenant: str) -> None:
    vault = _vault()
    data = {
        "account": account.strip().lower(),
        "refresh_token": refresh_token,
        "client_id": client_id.strip(),
        "tenant": (tenant or "common").strip(),
    }
    existing = vault.get(PROVIDER, caller="navig-email.graph")
    if existing is not None:
        vault.update(existing.id, data=data)
    else:
        vault.add(
            provider=PROVIDER,
            credential_type="oauth",
            data=data,
            metadata={"description": "Microsoft Graph delegated refresh token (Mail.Read)"},
        )


def save_client(client_id_value: str, tenant_value: str = "common") -> None:
    """Store the Entra app registration before the first connect (no token yet)."""
    vault = _vault()
    existing = vault.get(PROVIDER, caller="navig-email.graph")
    data = dict(getattr(existing, "data", None) or {}) if existing is not None else {}
    data.update({"client_id": client_id_value.strip(), "tenant": (tenant_value or "common").strip()})
    if existing is not None:
        vault.update(existing.id, data=data)
    else:
        vault.add(
            provider=PROVIDER,
            credential_type="oauth",
            data=data,
            metadata={"description": "Microsoft Graph app registration (client id, tenant)"},
        )


def remove() -> bool:
    try:
        vault = _vault()
        existing = vault.get(PROVIDER, caller="navig-email.graph")
        return bool(existing is not None and vault.delete(existing.id))
    except Exception:  # noqa: BLE001
        return False


def account() -> str:
    return load().get("account", "")


def tenant() -> str:
    return load().get("tenant", "common") or "common"


def client_id(explicit: str = "") -> str:
    """Client id: the argument, else the vault, else the environment."""
    import os

    return (
        explicit.strip()
        or load().get("client_id", "")
        or os.environ.get("NAVIG_GRAPH_CLIENT_ID", "").strip()
    )


def configured(explicit_client_id: str = "") -> bool:
    return bool(client_id(explicit_client_id) and load().get("refresh_token"))


# ── device-code flow ───────────────────────────────────────────────────────


def start_device_flow(
    client_id_value: str,
    *,
    tenant_value: str = "common",
    transport: Transport = _http_json,
) -> dict[str, Any]:
    """Begin the device flow: returns the code to show and the device_code to poll."""
    client = client_id_value.strip()
    if not client:
        raise GraphAuthError("no Microsoft client id — see `navig email graph setup`")
    url = f"{AUTHORITY}/{tenant_value or 'common'}/oauth2/v2.0/devicecode"
    status, payload = transport(
        "POST",
        url,
        {"Content-Type": "application/x-www-form-urlencoded"},
        {"client_id": client, "scope": SCOPE},
    )
    if status != 200 or not payload.get("device_code"):
        raise GraphAuthError(
            f"device-code request failed ({status}): {payload.get('error_description') or payload}"
        )
    return payload


def poll_device_flow(
    client_id_value: str,
    device_code: str,
    *,
    tenant_value: str = "common",
    interval: int = 5,
    expires_in: int = 900,
    transport: Transport = _http_json,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Poll until the operator approves, then store the refresh token. Returns the identity."""
    client = client_id_value.strip()
    url = f"{AUTHORITY}/{tenant_value or 'common'}/oauth2/v2.0/token"
    deadline = time.monotonic() + max(30, min(expires_in, 900))
    while time.monotonic() < deadline:
        status, payload = transport(
            "POST",
            url,
            {"Content-Type": "application/x-www-form-urlencoded"},
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": client,
                "device_code": device_code,
            },
        )
        if status == 200 and payload.get("refresh_token"):
            identity = _identity(payload["access_token"], client, tenant_value, transport)
            save(
                account=identity,
                refresh_token=str(payload["refresh_token"]),
                client_id=client,
                tenant=tenant_value or "common",
            )
            return {"account": identity, "tenant": tenant_value or "common", "client_id": client}
        error = str(payload.get("error") or "")
        if error == "authorization_pending":
            sleep(interval)
            continue
        if error == "slow_down":
            interval += 5
            sleep(interval)
            continue
        raise GraphAuthError(f"device-code flow ended: {error or status} {payload.get('error_description') or ''}")
    raise GraphAuthError("device-code flow timed out — run the connect command again")


def _identity(access_token: str, client_id_value: str, tenant_value: str, transport: Transport) -> str:
    if not access_token:
        return ""
    status, payload = transport(
        "GET", "https://graph.microsoft.com/v1.0/me", {"Authorization": f"Bearer {access_token}"}, None
    )
    if status == 200:
        return str(payload.get("mail") or payload.get("userPrincipalName") or "").lower()
    return ""


def access_token(*, transport: Transport = _http_json) -> str:
    """A fresh access token from the stored refresh token."""
    stored = load()
    if not stored.get("refresh_token"):
        raise GraphAuthError("Microsoft Graph is not connected — run `navig email graph connect`")
    url = f"{AUTHORITY}/{stored.get('tenant', 'common')}/oauth2/v2.0/token"
    status, payload = transport(
        "POST",
        url,
        {"Content-Type": "application/x-www-form-urlencoded"},
        {
            "grant_type": "refresh_token",
            "client_id": stored.get("client_id", ""),
            "refresh_token": stored["refresh_token"],
            "scope": SCOPE,
        },
    )
    if status != 200 or not payload.get("access_token"):
        raise GraphAuthError(
            f"token refresh failed ({status}): {payload.get('error_description') or payload.get('error')}"
        )
    if payload.get("refresh_token"):
        save(
            account=stored.get("account", ""),
            refresh_token=str(payload["refresh_token"]),
            client_id=stored.get("client_id", ""),
            tenant=stored.get("tenant", "common"),
        )
    return str(payload["access_token"])
