"""Deck/OS gateway API — read-only status plus a small, allow-listed control surface.

All routes live under ``/api/deck/music/*`` and are gated on the ``music`` module being
enabled (``requires_module`` → 403 while off, live). Auth is the gateway's global
``/api/deck/*`` middleware, so handlers do not wrap it themselves.

    GET  /api/deck/music/status     app/transport/auth + now playing
    GET  /api/deck/music/now        current track + playback state
    GET  /api/deck/music/queue      the queue
    POST /api/deck/music/control    {action: play|pause|toggle|next|previous|volume|mute}

This is the *existing* extension mechanism (the navig-games pattern): whatever surface wants
to show YouTube Music consumes these routes. No separate dashboard was added, because NAVIG
has no reusable media-player component and a bespoke one would be UI churn for no capability.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aiohttp import web

_log = logging.getLogger(__name__)

#: The only actions this route will run. Destructive/non-idempotent extras stay in the CLI.
_CONTROL_ACTIONS = {"play", "pause", "toggle", "next", "previous", "volume", "mute"}


def _ok(data: Any, status: int = 200):
    from aiohttp import web

    return web.json_response({"ok": True, "data": data}, status=status)


def _err(message: str, *, code: str = "INTERNAL_ERROR", status: int = 500):
    from aiohttp import web

    return web.json_response({"ok": False, "error": message, "error_code": code}, status=status)


def _service():
    from navig_youtube_music.service import MusicService

    return MusicService()


def _error_payload(exc: Exception) -> dict[str, Any]:
    return {
        "code": getattr(exc, "code", "INTERNAL_ERROR"),
        "message": str(exc),
        "hint": getattr(exc, "hint", ""),
    }


async def handle_status(request: "web.Request") -> "web.Response":  # noqa: ARG001
    try:
        data = await asyncio.to_thread(lambda: _service().status())
        return _ok(data)
    except Exception as exc:  # noqa: BLE001 - routes must not 500 the gateway
        _log.warning("music route status: %s", exc)
        return _err(str(exc), **{"code": getattr(exc, "code", "INTERNAL_ERROR")})


async def handle_now(request: "web.Request") -> "web.Response":  # noqa: ARG001
    try:
        data = await asyncio.to_thread(lambda: _service().now(required=False))
        return _ok(data)
    except Exception as exc:  # noqa: BLE001
        _log.warning("music route now: %s", exc)
        return _err(str(exc), **{"code": getattr(exc, "code", "INTERNAL_ERROR")})


async def handle_queue(request: "web.Request") -> "web.Response":  # noqa: ARG001
    try:
        data = await asyncio.to_thread(lambda: _service().queue().as_dict())
        return _ok(data)
    except Exception as exc:  # noqa: BLE001
        _log.warning("music route queue: %s", exc)
        return _err(str(exc), **{"code": getattr(exc, "code", "INTERNAL_ERROR")})


async def handle_control(request: "web.Request") -> "web.Response":
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _err("invalid JSON body", code="INVALID_INPUT", status=400)
    if not isinstance(body, dict):
        return _err("body must be a JSON object", code="INVALID_INPUT", status=400)
    action = str(body.get("action") or "").strip().lower()
    if action not in _CONTROL_ACTIONS:
        return _err(
            f"unknown action {action!r}",
            code="UNSUPPORTED_CAPABILITY",
            status=400,
        )
    try:
        data = await asyncio.to_thread(lambda: _control(action, body))
        return _ok(data)
    except Exception as exc:  # noqa: BLE001
        _log.warning("music route control %s: %s", action, exc)
        payload = _error_payload(exc)
        status = 409 if payload["code"] in {"NO_ACTIVE_TRACK", "VERIFICATION_FAILED"} else 500
        return _err(payload["message"], code=payload["code"], status=status)


def _control(action: str, body: dict[str, Any]) -> dict[str, Any]:
    service = _service()
    if action == "play":
        return service.play(video_id=str(body.get("video_id") or "")).as_dict()
    if action == "pause":
        return service.pause().as_dict()
    if action == "toggle":
        return service.toggle().as_dict()
    if action == "next":
        return service.next().as_dict()
    if action == "previous":
        return service.previous().as_dict()
    if action == "volume":
        return service.volume(int(body["volume"]) if body.get("volume") is not None else None).as_dict()
    if action == "mute":
        return service.mute(muted=bool(body.get("mute", True))).as_dict()
    raise ValueError(f"unreachable action {action!r}")


def register(app: "web.Application") -> None:
    """Mount the routes; called from the ``gateway:register_routes`` hook."""
    from navig.modules.gate import requires_module

    gated = requires_module("music")
    app.router.add_get("/api/deck/music/status", gated(handle_status))
    app.router.add_get("/api/deck/music/now", gated(handle_now))
    app.router.add_get("/api/deck/music/queue", gated(handle_queue))
    app.router.add_post("/api/deck/music/control", gated(handle_control))
