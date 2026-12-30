"""Deck routes — how NAVIG surfaces open Glass through the daemon.

AUTH: these live under ``/api/deck/*`` and ride the standard deck auth like
every other module route (constant-time ``deck.api_key`` for remote callers,
loopback local-desktop bypass for the OS on the same machine). The viewer
never sees a token: the authenticated hop is NAVIG's own, then a local spawn —
there is no socket in Glass to authenticate *to*, which is the point.

Gated on the ``glass`` module being enabled (``requires_module`` — fails
closed), so the integration is a real permission: switch the module off and
both routes 403 while the standalone viewer is untouched.

  GET  /api/deck/glass/status → {installed, exe, version?, kinds?, ...}
  POST /api/deck/glass/open   → body {"path": "..."} → {ok, exe, path} |
                                400 path invalid · 404 glass_not_installed
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

try:
    from aiohttp import web
except ImportError:  # pragma: no cover — gateway always has aiohttp
    web = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_BASE = "/api/deck/glass"


def _json(data: dict[str, Any], status: int = 200):
    return web.json_response(data, status=status)


async def _status_handler(request) -> "web.Response":
    from navig_glass.commands import _install_payload
    from navig_glass.discover import candidates, find_install

    # Discovery spawns a process — never on the event loop (a sync scan behind
    # one request froze the gateway once; see navig-agentctl's route header).
    install = await asyncio.to_thread(find_install)
    if install is None:
        return _json(
            {"installed": False, "searched": [str(p) for p in candidates()]},
        )
    return _json(_install_payload(install))


async def _open_handler(request) -> "web.Response":
    from navig.platform.paths import resolve_user_path

    from navig_glass.discover import find_install, spawn_viewer

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — unparseable body is a client error
        return _json({"detail": "json_body_required"}, status=400)
    raw = body.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return _json({"detail": "path_required"}, status=400)
    try:
        target = resolve_user_path(raw)
    except Exception:  # noqa: BLE001
        return _json({"detail": "path_unresolvable", "path": raw}, status=400)
    if not target.is_file():
        return _json({"detail": "path_not_found", "path": str(target)}, status=400)
    install = await asyncio.to_thread(find_install)
    if install is None:
        return _json({"detail": "glass_not_installed"}, status=404)
    try:
        await asyncio.to_thread(spawn_viewer, install.exe, target)
    except Exception as exc:  # noqa: BLE001 — surfaced honestly, never swallowed
        logger.warning("navig-glass: launch failed for %s: %s", install.exe, exc)
        return _json({"detail": "launch_failed", "error": str(exc)}, status=500)
    return _json({"ok": True, "exe": str(install.exe), "path": str(target)})


def register(app) -> None:
    """Mount the Glass routes on the gateway app (module-gated)."""
    from navig.modules.gate import requires_module

    app.router.add_get(f"{_BASE}/status", requires_module("glass")(_status_handler))
    app.router.add_post(f"{_BASE}/open", requires_module("glass")(_open_handler))
    logger.debug("navig-glass: deck routes mounted at %s", _BASE)
