"""Hosted NAVIG wiring for the signing plugin.

Read-only routes only:

    GET  /api/deck/signing/status?dir=<project>       policy/enforcement/latest artifact
    POST /api/deck/signing/verify  {dir, artifact?}   signature verification

There is deliberately no signing route: a compromised renderer must not be able to make
the brain sign an arbitrary binary. Signing is a CLI verb with an explicit `--approve`,
and the project's own script performs the policy checks.
"""

from __future__ import annotations

import logging
from typing import Any

from navig_signing import runner

_log = logging.getLogger(__name__)
_REGISTERED = False


def _json(data: Any, status: int = 200):
    from aiohttp import web

    ok = status < 400
    return web.json_response({"ok": ok, "data": data} if ok else {"ok": False, "error": data}, status=status)


def _project_param(value: Any) -> str:
    path = str(value or "").strip()
    if not path:
        raise runner.SigningError("a project directory is required")
    return path


async def handle_status(request: Any):
    try:
        data = runner.signing_status(_project_param(request.query.get("dir")))
    except runner.SigningError as exc:
        return _json(str(exc), 400)
    return _json(data)


async def handle_verify(request: Any):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - no body is a usage error, not a crash
        body = {}
    try:
        data = runner.verify(
            _project_param((body or {}).get("dir")),
            artifact=(body or {}).get("artifact"),
            mode=runner.allowed_mode(str((body or {}).get("mode", "production"))),
        )
    except runner.SigningError as exc:
        return _json(str(exc), 400)
    return _json(data)


def _register_deck_routes(event: Any) -> None:
    app = (getattr(event, "context", None) or {}).get("app")
    if app is None:
        return
    app.router.add_get("/api/deck/signing/status", handle_status)
    app.router.add_post("/api/deck/signing/verify", handle_verify)


def _signing_module_def():
    try:
        from navig.modules.registry import ModuleDef, ModuleKind
    except Exception:  # noqa: BLE001 - optional: the CLI works without the module registry
        return None
    try:
        return ModuleDef(
            id="windows_signing",
            label="Windows signing",
            description="Read-only Windows signing state for projects: publisher, certificate, package verification, readiness.",
            kind=ModuleKind.APP,
            category="operate",
            icon="shield-check",
            capability=None,
            surfaces=["os-tile:windows_signing"],
            requires=["gateway"],
            default_enabled=True,
            source="plugin",
            app_category="Settings",
            scope="brain",
        )
    except Exception:  # noqa: BLE001
        return None


def register() -> None:
    """navig.plugins entry point: hooks only, degrade-never-blocks-boot."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.core.hooks import register_hook
    except Exception as exc:  # noqa: BLE001 - standalone use / older core
        _log.debug("signing: hook bus unavailable (%s)", exc)
        return
    register_hook("gateway:register_routes", _register_deck_routes)
    module = _signing_module_def()
    if module is not None:
        try:
            from navig.modules.registry import register_module

            register_module(module)
        except Exception as exc:  # noqa: BLE001 - optional surface
            _log.warning("signing: module registry unavailable (%s)", exc)
    _REGISTERED = True
