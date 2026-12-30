"""navig-contacts plugin entry point.

Deliberately registers **no** ModuleDef. Core already carries a `contacts`
module definition, and it knows things this package does not: that Contacts
renders as a tab inside the desktop Messages app (`merged_into="messages"`,
which is what keeps its deep-links alive) and that it requires the gateway.
Registering a second definition for the same id replaced that one and quietly
promoted Contacts to a top-level tile.

The CLI registers through the ``navig.commands`` entry-point group in
pyproject.toml. The one thing registered here is the read-only deck API that
the desktop Contacts tab browses books through (``deck_routes``).
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)


def register() -> None:
    """Hook the contact-browsing deck routes onto the gateway, if there is one."""
    try:
        from navig.core.hooks import register_hook

        register_hook("gateway:register_routes", _register_deck_routes)
    except Exception as exc:  # noqa: BLE001 — standalone / CLI process: no gateway
        _log.debug("navig-contacts: gateway hook not registered (%s)", exc)


def _register_deck_routes(event) -> None:
    """Handler for ``gateway:register_routes`` — mounts the contacts deck API."""
    app = (getattr(event, "context", None) or {}).get("app")
    if app is None:
        return
    try:
        from navig_contacts.deck_routes import register

        register(app)
        _log.debug("navig-contacts: deck API routes mounted")
    except Exception as exc:  # noqa: BLE001 — never break the gateway boot
        _log.warning("navig-contacts: could not mount deck routes (%s)", exc)
