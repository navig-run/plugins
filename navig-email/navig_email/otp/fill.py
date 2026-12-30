"""Hand a held code to the browser — the last metre of the one-time-code path.

Two callers need the same three moves: check that navig-browser can actually be driven,
open a session on the flow's page, and report the result as a plain dict a terminal or a
Telegram answer can print. They live here so the card the operator presses can never drift
from the command the operator tests by hand (`navig email otp fill`).

The bridge purges the code as it fills it (`navig_browser.otp_bridge.fill_for_flow` calls
`registry.take_code`), so a fill is one-shot by construction: a second press finds no code
and says so instead of typing something stale into a login form.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
from typing import Any

logger = logging.getLogger("navig_email")

__all__ = ["available", "fill_flow", "fill_for_paths"]


def available() -> bool:
    """True when navig-browser is installed and its controller can be imported."""
    try:
        return importlib.util.find_spec("navig_browser.controller") is not None
    except (ImportError, ValueError):  # a broken install must not raise from a status check
        return False


def fill_flow(
    registry: Any, flow_id: str, *, url: str = "", submit: bool | None = True
) -> dict[str, Any]:
    """Fill *flow_id* in a fresh browser session and return `FillResult.to_public()`."""
    from navig_browser.controller import BrowserController
    from navig_browser.otp_bridge import fill_for_flow

    async def run() -> dict[str, Any]:
        controller = BrowserController()
        await controller.start()
        try:
            if url:
                await controller.navigate(url)
            result = await fill_for_flow(controller, registry, flow_id, submit=submit)
            return result.to_public()
        finally:
            await controller.stop()

    return asyncio.run(run())


def fill_for_paths(paths: Any, flow_id: str, *, url: str = "", submit: bool = True) -> dict[str, Any]:
    """Open the space's registry, fill the flow, and learn from a successful fill."""
    from . import service

    registry = service.registry_for(paths)
    try:
        flow = registry.flow(flow_id)
        if flow is None:
            return {"success": False, "error": "no such flow"}
        result = fill_flow(registry, flow_id, url=url or flow.page_url, submit=submit)
    finally:
        close = getattr(registry, "close", None)
        if callable(close):
            close()
    if result.get("success"):
        try:
            service.learn_from_flow(paths, flow_id)
        except Exception:  # noqa: BLE001 - learning is a bonus, never a reason to call a fill failed
            logger.debug("learn_from_flow failed for %s", flow_id, exc_info=True)
    return result
