"""navig-router plugin entry point.

Registers the free, toggleable ``router`` ModuleDef (the gate every HTTP route
rides) and mounts the router's routes on the gateway via
``gateway:register_routes``. No transport, account store or daemon of its own:
keys come from the NAVIG vault at call time, and accounting is local files.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _router_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="router",
        label="LLM Router",
        description=(
            "One native OpenAI- and Anthropic-compatible endpoint over the providers you "
            "already have keys for — aliases, fallbacks, retries, cost and latency."
        ),
        kind=ModuleKind.SERVICE,
        category="tools",
        icon="route",
        capability=None,
        surfaces=["cli:router"],
        requires=["gateway"],
        default_enabled=True,
        source="plugin",
        app_category="Systems",
        about=[
            "Every model you can reach is one address: `navig/fast`, `navig/smart`, "
            "`navig/local`, `navig/mimo`. Each alias carries a fallback chain, so a rate "
            "limit, a timeout or a dead key moves the request instead of failing it.",
            "Keys stay in the NAVIG vault. The config stores a reference — `vault:anthropic` "
            "or an item id — and the router resolves it at call time, never logging it.",
            "Point Claude Code at ANTHROPIC_BASE_URL, Copilot BYOK at /v1, or a NAVIG agent "
            "at the same endpoint, and switch between them with /model or the alias name.",
        ],
        features=[
            "OpenAI-compatible /v1/chat/completions and an Anthropic-compatible /v1/messages",
            "Aliases with priority, cheapest, lowest-latency and round-robin routing",
            "Retries with exponential backoff, then provider failover",
            "Tool-call, image, stop-reason and streaming translation in both directions",
            "Per-request, per-provider and per-alias tokens, cost and latency accounting",
            "A redacted request log, and `/v1/models` as the live alias registry",
            "Per-key auth from a minted local token or a vault-stored token",
        ],
        settings_schema=[
            {
                "key": "strategy",
                "kind": "select",
                "label": "Default routing strategy",
                "description": "Aliases can override this; a request can override both.",
                "default": "priority",
                "options": [
                    {"value": "priority", "label": "Priority (the chain as written)"},
                    {"value": "cheapest", "label": "Cheapest known price first"},
                    {"value": "lowest-latency", "label": "Lowest recorded latency first"},
                    {"value": "round-robin", "label": "Round-robin across the chain"},
                ],
            },
            {
                "key": "retries",
                "kind": "number",
                "label": "Retries per provider",
                "description": "Only transient errors (429/5xx/timeout) are retried.",
                "default": 2,
                "min": 0,
                "max": 6,
                "step": 1,
            },
            {
                "key": "auth_enabled",
                "kind": "toggle",
                "label": "Require a router token",
                "description": "Send `Authorization: Bearer` or `x-api-key` to /v1 endpoints.",
                "default": True,
            },
        ],
    )


def register() -> None:
    """Idempotently register the module and the gateway route hook."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_router_module_def())
    except Exception as exc:  # noqa: BLE001 — a partial core must not break boot
        _log.warning("navig-router: module registry unavailable (%s)", exc)
    try:
        from navig.core.hooks import register_hook
    except Exception as exc:  # noqa: BLE001
        _log.warning("navig-router: hook bus unavailable (%s)", exc)
        return
    register_hook("gateway:register_routes", _register_routes)
    _REGISTERED = True
    _log.info("navig-router: module + routes registered")


def _register_routes(event) -> None:
    app = (getattr(event, "context", None) or {}).get("app")
    if app is None:
        return
    from navig_router import deck_routes

    deck_routes.register(app)
    _log.debug("navig-router: routes mounted")


def module_def():
    """Exposed for tests and the CLI."""
    return _router_module_def()
