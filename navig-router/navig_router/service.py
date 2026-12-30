"""Shared runtime — one router, one auth manager, one status snapshot.

The gateway routes and the CLI must see the same registry, stats and tokens;
this module is the single place that constructs them. Nothing here imports
aiohttp, so the CLI works with the daemon stopped.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from .auth import AuthManager
from .config import config_path, data_root, load_registry
from .router import Router

_lock = threading.RLock()
_router: Router | None = None
_auth: AuthManager | None = None
_auth_key: tuple[str, bool, str] | None = None


def get_router(*, reload: bool = False) -> Router:
    global _router
    with _lock:
        if _router is None or reload:
            _router = Router(load_registry())
        return _router


def reset_router() -> None:
    """Drop the process singletons (tests, and after a config edit)."""
    global _router, _auth, _auth_key
    with _lock:
        _router = None
        _auth = None
        _auth_key = None


async def aclose_router() -> None:
    """Close the transport's connection pool when the gateway shuts down."""
    with _lock:
        router = _router
    close = getattr(getattr(router, "transport", None), "aclose", None)
    if close is not None:
        await close()


def get_auth(router: Router | None = None) -> AuthManager:
    """One auth manager per (data dir, settings) — the token file caches by mtime."""
    global _auth, _auth_key
    router = router or get_router()
    key = (str(data_root()), router.settings.auth_enabled, router.settings.auth_vault_ref)
    with _lock:
        if _auth is None or _auth_key != key:
            _auth = AuthManager(
                data_root(),
                enabled=router.settings.auth_enabled,
                vault_ref=router.settings.auth_vault_ref,
            )
            _auth_key = key
        return _auth


def vault_token(router: Router | None = None) -> str:
    router = router or get_router()
    return router.secrets.vault_token(router.settings.auth_vault_ref)


def auth_snapshot(router: Router | None = None) -> dict[str, Any]:
    router = router or get_router()
    return get_auth(router).status(vault_token=vault_token(router))


def module_enabled() -> bool | None:
    """The live module state, without booting plugin discovery from a CLI call.

    Importing ``navig.modules.registry`` pulls the whole plugin catalog and its
    log lines; the daemon already has it loaded, so read that module when it is
    present and report ``None`` (unknown) otherwise.
    """
    import sys  # noqa: PLC0415

    module = sys.modules.get("navig.modules.registry")
    if module is None:
        return None
    try:
        return bool(module.get_registry().is_enabled("router"))
    except Exception:  # noqa: BLE001 — the CLI also runs on a partial install
        return None


def provider_keys(router: Router | None = None) -> list[dict[str, Any]]:
    """Present/missing per provider — never a value."""
    router = router or get_router()
    rows: list[dict[str, Any]] = []
    for provider in router.registry.providers.values():
        status = router.secrets.status(provider.key_ref) if provider.key_ref else "none"
        rows.append({
            "provider": provider.id,
            "required": provider.requires_key,
            "reference": provider.key_ref or None,
            "status": status,
            "present": status == "present" or (not provider.requires_key and status == "none"),
            "enabled": provider.enabled,
        })
    return rows


def status_snapshot(router: Router | None = None) -> dict[str, Any]:
    router = router or get_router()
    stats = router.stats.summary()
    keys = provider_keys(router)
    providers: dict[str, Any] = {}
    for provider in router.registry.providers.values():
        key_row = next(row for row in keys if row["provider"] == provider.id)
        provider_stats = stats["providers"].get(provider.id) or {}
        providers[provider.id] = {
            "api": provider.api,
            "base_url": provider.base_url,
            "enabled": provider.enabled,
            "required": provider.requires_key,
            "key": key_row["status"],
            "key_reference": provider.key_ref or None,
            "models": len(provider.models),
            "requests": provider_stats.get("requests", 0),
            "errors": provider_stats.get("errors", 0),
            "latency": provider_stats.get("latency") or {},
        }
    aliases = {}
    for alias in router.registry.aliases.values():
        alias_stats = stats["aliases"].get(alias.name) or {}
        aliases[alias.name] = {
            "primary": alias.primary,
            "targets": list(alias.targets),
            "strategy": alias.strategy or router.settings.strategy,
            "description": alias.description,
            "requests": alias_stats.get("requests", 0),
            "errors": alias_stats.get("errors", 0),
            "cost_usd": alias_stats.get("cost_usd", 0.0),
        }
    return {
        "version": "0.1.0",
        "module_enabled": module_enabled(),
        "config": str(config_path()),
        "config_source": router.registry.source,
        "settings": {
            "strategy": router.settings.strategy,
            "retries": router.settings.retries,
            "timeout": router.settings.timeout,
            "auth_enabled": router.settings.auth_enabled,
        },
        "auth": auth_snapshot(router),
        "providers": providers,
        "aliases": aliases,
        "totals": stats["totals"],
        "endpoints": [
            "POST /v1/chat/completions",
            "POST /v1/messages",
            "POST /v1/messages/count_tokens",
            "GET /v1/models",
            "GET /router/health",
        ],
    }


def test_alias(router: Router, alias: str, prompt: str = "Reply with the single word: ok",
               *, strategy: str | None = None, allow_fallback: bool = True,
               ) -> dict[str, Any]:
    """Send one tiny prompt through the router (the CLI's ``test`` command)."""
    import asyncio  # noqa: PLC0415

    body = {
        "model": alias,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 32,
        "temperature": 0,
    }
    outcome = asyncio.run(router.complete(
        body, strategy=strategy, allow_fallback=allow_fallback, client="navig-router-cli"))
    choice = (outcome.response.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    return {
        "alias": alias,
        "target": outcome.target.label,
        "strategy": outcome.plan.strategy,
        "latency_ms": outcome.latency_ms,
        "reply": str(message.get("content") or "")[:500],
        "finish_reason": choice.get("finish_reason"),
        "usage": outcome.usage.to_dict(),
        "attempts": [attempt.to_dict() for attempt in outcome.attempts],
    }


def data_files() -> dict[str, Path]:
    root = data_root()
    return {
        "config": config_path(),
        "tokens": root / "tokens.json",
        "stats": root / "stats.json",
        "log": root / "requests.jsonl",
    }



