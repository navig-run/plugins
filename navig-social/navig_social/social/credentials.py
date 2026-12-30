"""Credential lookup for social publishers.

Tokens are keyed by the same ``vaultProvider`` name the deck Settings UI uses
(``twitter``, ``linkedin``, ``reddit``, ``facebook``, ``instagram``,
``youtube``, …). Resolution order: environment variable → vault. Env first so
tests and power users can override without touching the vault.
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)


def get_token(provider: str, account: str | None = None) -> str | None:
    """Return the access token/secret for *provider* (one account's, when given), or None.

    ``account`` selects one of several connected accounts (social/accounts.py); None, or
    the default account's id, is the classic ``<provider>`` slot.
    """
    if account:
        from navig_social.social.accounts import is_default, token_label

        if not is_default(provider, account):
            return _vault_secret(token_label(provider, account))
    for env in (
        f"NAVIG_{provider.upper()}_TOKEN",
        f"{provider.upper()}_TOKEN",
        f"{provider.upper()}_ACCESS_TOKEN",
    ):
        val = os.environ.get(env)
        if val:
            return val
    return _vault_secret(provider)


def _vault_secret(label: str) -> str | None:
    try:
        from navig_vault.core import get_vault

        secret = get_vault().get_secret(label)
        # navig's SecretStr self-redacts in str() and exposes .reveal();
        # support pydantic-style .get_secret_value() too. NEVER str() — that
        # returns the literal "***" mask, not the token.
        if hasattr(secret, "reveal"):
            val = secret.reveal()
        elif hasattr(secret, "get_secret_value"):
            val = secret.get_secret_value()
        else:
            val = str(secret) if secret is not None else None
        return val or None
    except Exception:  # noqa: BLE001 — missing item / locked vault → not configured
        return None


def get_config(provider: str, key: str) -> Any | None:
    """Return a non-secret config field (e.g. a page id, subreddit) for *provider*.

    Resolution order: ``NAVIG_<PROVIDER>_<KEY>`` env → ``adapters.social.<provider>.<key>``
    → ``adapters.<provider>.<key>``, which is where the Deck's Settings page saves it.
    """
    env = os.environ.get(f"NAVIG_{provider.upper()}_{key.upper()}")
    if env:
        return env
    try:
        from navig_sdk.settings import get_path

        for path in (f"adapters.social.{provider}.{key}", f"adapters.{provider}.{key}"):
            value = get_path(path)
            if value not in (None, ""):
                return value
        return None
    except Exception:  # noqa: BLE001
        return None
