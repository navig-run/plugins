"""Capability probe: which social accounts NAVIG can post as (``navig.capabilities``).

Reads the same stored state as ``navig social status`` (no ``--check``: no network call,
no token refresh) and reports presence only — never a token or app credential.
"""

from __future__ import annotations

from typing import Any


def probe() -> dict[str, Any]:
    from navig_social.social import oauth
    from navig_social.social.accounts import list_accounts

    accounts: list[dict[str, Any]] = []
    for row in oauth.provider_status(check=False):
        provider = row["provider"]
        if str(row.get("app_creds", "")).startswith("missing"):
            accounts.append({"provider": provider, "state": "missing",
                             "next_step": "add the app credentials to the vault"})
            continue
        if not row.get("token"):
            accounts.append({"provider": provider, "state": "missing",
                             "next_step": f"navig social connect {provider}"})
            continue
        # A token that cannot renew itself works for about an hour, then stops.
        state = "expires" if row.get("refresh") is False else "connected"
        linked = list_accounts(provider) or [{"id": "", "label": ""}]
        missing = row.get("refresh_missing")  # which accounts cannot renew, when known
        for account in linked:
            acct_state = state
            if state == "expires" and missing is not None:
                acct_state = "expires" if (account.get("id") or "") in missing else "connected"
            accounts.append({
                "provider": provider,
                "id": account.get("id") or "",
                "label": account.get("label") or "",
                "state": acct_state,
                "next_step": ("navig social refresh " + provider) if acct_state == "expires"
                else "navig social status --check",
            })
    return {"accounts": accounts}
