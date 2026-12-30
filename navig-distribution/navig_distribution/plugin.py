"""navig-distribution — the plugin entry point.

Wires the **Distribution** app into a running NAVIG daemon:

  * **Deck routes** — ``/api/deck/distribution/*`` register via core's
    ``gateway:register_routes`` hook, each gated on the ``distribution`` module.
  * **Module catalog** — registers the free, toggleable ``distribution`` ModuleDef
    that is the desktop tile (``os-tile:distribution``).
  * **CLI** — ``navig distribution`` via the ``navig.commands`` entry point.

Distribution is free and toggleable, like Social. It depends on core's store,
module gate and platform paths, so it declares ``mode = "extension"``.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _distribution_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="distribution",
        label="Distribution",
        description="Find where each project belongs, write it well, publish on purpose.",
        kind=ModuleKind.APP,
        category="grow",
        icon="megaphone",
        capability=None,
        surfaces=["os-tile:distribution", "cli:distribution"],
        requires=["gateway"],
        default_enabled=True,
        source="plugin",
        app_category="Create",
        scope="brain",
        about=[
            "One distribution desk for your whole portfolio: projects, the channels that "
            "actually fit each of them, campaigns, original copy, identities, approvals and "
            "the publication journal.",
            "A channel means something different to each project, so eligibility is stored "
            "per project with the reasons that produced it. Nineteen years of directory "
            "listings and audited research arrive with the app; everything else is added by "
            "discovery, never by guessing.",
            "Nothing is automated by default. A destination is MANUAL unless it states that "
            "automation is acceptable, and AUTO requires an allowlist entry the operator "
            "commits on purpose.",
        ],
        features=[
            "Project registry with verified claims, canon rules and readiness checks",
            "Project-scoped channel eligibility, fit scores and the reasons behind them",
            "Block-level AI content studio: rewrite one paragraph, keep every version",
            "Identities with their own voice, disclosure and authorization",
            "Approvals bound to the exact content hash, identity and destination",
            "Publication journal with manual packages, verification and honest analytics",
        ],
        settings_schema=[
            {
                "key": "default_mode",
                "kind": "select",
                "label": "Most permissive mode the app may propose",
                "description": "Destinations always keep their own floor; this can only lower it.",
                "default": "approval",
                "options": [
                    {"value": "manual", "label": "Manual only"},
                    {"value": "approval", "label": "Approval required"},
                ],
            },
            {
                "key": "stale_days",
                "kind": "number",
                "label": "Re-verify a channel after (days)",
                "description": "A verification older than this blocks a publication.",
                "default": 120,
                "min": 14,
                "max": 365,
                "step": 1,
                "unit": "days",
            },
            {
                "key": "auto_mirror_receipts",
                "kind": "toggle",
                "label": "Mirror NAVIG Social receipts",
                "description": "Record a delegated publish in Social's receipt ledger.",
                "default": True,
            },
        ],
    )


def register() -> None:
    """Idempotently register the module + the gateway route hook."""
    global _REGISTERED
    if _REGISTERED:
        return

    try:
        from navig.modules.registry import register_module

        register_module(_distribution_module_def())
    except Exception as exc:  # pragma: no cover — partial/old core
        _log.warning("navig-distribution: module registry unavailable (%s)", exc)

    _register_telegram_cards()
    _register_telegram_commands()

    try:
        from navig.core.hooks import register_hook
    except Exception as exc:  # pragma: no cover
        _log.warning("navig-distribution: hook bus unavailable (%s)", exc)
        return

    register_hook("gateway:register_routes", _register_deck_routes)
    _REGISTERED = True
    _log.info("navig-distribution: module + deck routes registered")


def _register_deck_routes(event) -> None:
    """Mount the Distribution routes on the gateway app (plain def: the hook is sync)."""
    app = (getattr(event, "context", None) or {}).get("app")
    if app is None:
        return
    from navig_distribution import deck_routes

    deck_routes.register(app)
    _log.debug("navig-distribution: routes mounted")


def _register_telegram_cards() -> None:
    """``dist`` review cards and the ``tc`` testing centre.

    Buttons are handled by the gateway (the only process allowed to poll the bot), so the
    prefixes are registered at boot. A core without the card framework keeps today's
    plain-text review: the CLI still works, it simply has no buttons.
    """
    try:
        from navig.telegram.cards import register_card_action
    except ImportError:
        _log.info("navig-distribution: this navig has no card framework — review stays text")
        return
    from navig_distribution import telegram_cards, testing_center

    register_card_action(telegram_cards.PREFIX, telegram_cards.handle, module="distribution")
    register_card_action(testing_center.PREFIX, testing_center.handle, module="distribution")


def _register_telegram_commands() -> None:
    """`/vacation [on|off]` — vacation mode from the chat.

    A core without the plugin command seam keeps today's behaviour: the switch stays on the
    CLI. The seam refuses a core name, so this cannot shadow anything the platform answers.
    """
    try:
        from navig.telegram.plugin_commands import register
    except ImportError:
        _log.info("navig-distribution: this navig has no plugin command seam — no /vacation")
        return
    from navig_distribution import tg_command

    if register(
        "vacation",
        tg_command.handle_vacation,
        description="Vacation mode: status, or /vacation on|off",
        usage="/vacation [on|off]",
        plugin="distribution",
    ):
        _log.info("navig-distribution: /vacation registered in the chat")


def module_def():
    """Exposed for tests and the CLI (`navig distribution status`)."""
    return _distribution_module_def()
