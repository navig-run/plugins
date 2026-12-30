"""Deck API for the Debrief tile — list, inspect and build session debriefs.

Routes live under ``/api/deck/debrief/*`` and are gated on the ``debrief`` module
being enabled (``requires_module`` → 403 ``module_disabled`` when off, live, no
restart), so the per-space toggle governs the tile exactly as it governs the CLI
verb and the agent tool.

They answer **this computer only**: a debrief manifest carries absolute paths and
a report is a local file, so handing them to a remote caller would leak the
operator's filesystem. A build shells out to a headless browser, so it runs in a
worker thread and never blocks the gateway loop.

Handlers never 500 the gateway: a bad request is a structured 4xx, an unexpected
error a structured 500 with the message.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - the gateway always has aiohttp
    from aiohttp import web

_log = logging.getLogger(__name__)
_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
MAX_REPORT_BYTES = 8 * 1024 * 1024


def _ok(data: Any, status: int = 200):
    from aiohttp import web

    return web.json_response({"ok": True, "data": data}, status=status)


def _err(msg: str, status: int = 400, **extra: Any):
    from aiohttp import web

    return web.json_response({"ok": False, "error": msg, **extra}, status=status)


def _is_local(request: "web.Request") -> bool:
    try:
        from navig.gateway.deck.auth import is_local_request
    except ImportError:  # an older core without the public helper: refuse, never guess
        return False
    return is_local_request(request)


def _local_only(handler):
    async def wrapped(request):
        if not _is_local(request):
            return _err("debriefs are only reachable from this computer", 403, code="local_only")
        return await handler(request)

    wrapped.__name__ = handler.__name__
    return wrapped


async def _body(request: "web.Request") -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001 — a missing/malformed body is an empty one
        return {}
    return data if isinstance(data, dict) else {}


def _root() -> Path:
    from navig_debrief.service import default_root

    return default_root()


def _summary(folder: Path) -> dict[str, Any] | None:
    manifest = folder / "manifest.json"
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — a half-written manifest is skipped, not fatal
        return None
    session = data.get("session") or {}
    report_path = folder / "index.html"
    deck_path = folder / "presentation.html"
    return {
        "id": folder.name,
        "title": session.get("title") or folder.name,
        "sessionId": session.get("id"),
        "cwd": session.get("cwd"),
        "startedAt": session.get("startedAt"),
        "durationMs": session.get("durationMs"),
        "stats": data.get("stats") or {},
        "sections": data.get("sections") or [],
        # A presentation-only folder (bare `navig debrief`) has no report — null,
        # never a path that 404s. Report folders keep their exact old shape.
        "report": str(report_path) if report_path.is_file() else None,
        "presentation": str(deck_path) if deck_path.is_file() else None,
        "presentationMode": data.get("presentationMode"),
        "generatedAt": data.get("generatedAt"),
        "shot": (data.get("reportShot") or None),
    }


def _entries() -> list[dict[str, Any]]:
    root = _root()
    if not root.is_dir():
        return []
    folders = [p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")]
    folders.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    rows = [_summary(p) for p in folders]
    return [r for r in rows if r]


def _safe_dir(deb_id: str) -> Path:
    if not _ID_RE.match(deb_id or ""):
        raise ValueError("invalid debrief id")
    root = _root().resolve()
    target = (root / deb_id).resolve()
    if root not in target.parents:
        raise ValueError("invalid debrief id")
    if not target.is_dir():
        raise FileNotFoundError(deb_id)
    return target


def _read_report(folder: Path) -> str:
    """The rendered report's HTML, for the OS/Dock preview pane.

    Text in, not a file response: the renderer reaches the brain through a JSON
    proxy, so the page is embedded with ``srcDoc`` instead of being fetched as a
    document. Bounded so one huge report cannot be used to exhaust the proxy.
    """
    return _read_page(folder, "index.html", "report")


def _read_presentation(folder: Path) -> str:
    """The slide deck's HTML — same contract and bounds as :func:`_read_report`."""
    return _read_page(folder, "presentation.html", "presentation")


def _read_page(folder: Path, name: str, label: str) -> str:
    page = folder / name
    if not page.is_file():
        raise FileNotFoundError(folder.name)
    if page.stat().st_size > MAX_REPORT_BYTES:
        raise ValueError(f"{label} is too large to preview (use the file on disk)")
    return page.read_text(encoding="utf-8", errors="replace")


async def handle_list(request: "web.Request") -> "web.Response":
    """GET — every built debrief, newest first."""
    return _ok({"root": str(_root()), "debriefs": _entries()})


async def handle_get(request: "web.Request") -> "web.Response":
    """GET /{id} — one debrief's manifest plus its section list."""
    try:
        folder = _safe_dir(request.match_info.get("id", ""))
    except ValueError as exc:
        return _err(str(exc), 400)
    except FileNotFoundError:
        return _err("no such debrief", 404)
    summary = _summary(folder)
    if summary is None:
        return _err("no manifest for that debrief", 404)
    return _ok(summary)


async def handle_html(request: "web.Request") -> "web.Response":
    """GET /{id}/html — the report as text, for embedding with ``srcDoc``."""
    try:
        folder = _safe_dir(request.match_info.get("id", ""))
    except ValueError as exc:
        return _err(str(exc), 400)
    except FileNotFoundError:
        return _err("no such debrief", 404)
    try:
        html = await asyncio.to_thread(_read_report, folder)
    except FileNotFoundError:
        return _err("that debrief has no index.html", 404)
    except ValueError as exc:
        return _err(str(exc), 413)
    except OSError as exc:
        _log.warning("debrief html route: %s", exc)
        return _err(f"cannot read the report: {exc}", 500)
    return _ok({"id": folder.name, "html": html})


async def handle_presentation(request: "web.Request") -> "web.Response":
    """GET /{id}/presentation — the slide deck as text, for ``srcDoc`` embedding."""
    try:
        folder = _safe_dir(request.match_info.get("id", ""))
    except ValueError as exc:
        return _err(str(exc), 400)
    except FileNotFoundError:
        return _err("no such debrief", 404)
    try:
        html = await asyncio.to_thread(_read_presentation, folder)
    except FileNotFoundError:
        return _err("that debrief has no presentation.html", 404)
    except ValueError as exc:
        return _err(str(exc), 413)
    except OSError as exc:
        _log.warning("debrief presentation route: %s", exc)
        return _err(f"cannot read the presentation: {exc}", 500)
    return _ok({"id": folder.name, "html": html})


async def handle_build(request: "web.Request") -> "web.Response":
    """POST — build a debrief.

    Body: ``{session?, out?, story?, shots?, width?, present?, profile?,
    technical?, capture?}``. ``session`` accepts an id substring,
    ``last``/empty for the newest one, or a transcript path. ``present: true``
    builds the slide presentation instead of the scrolling report.
    """
    payload = await _body(request)
    shots = bool(payload.get("shots", True))
    width = payload.get("width")
    try:
        width = int(width) if width is not None else 1280
    except (TypeError, ValueError):
        return _err("width must be an integer", 400)
    width = max(960, min(1920, width))
    try:
        from navig_debrief import service
        from navig_debrief.facts import DebriefError

        if payload.get("present"):
            profile = str(payload.get("profile") or "standard").strip().lower()
            if profile not in {"standard", "board"}:
                return _err("profile must be standard or board", 400)
            manifest = await asyncio.to_thread(
                service.build_presentation,
                session=payload.get("session") or None,
                out=payload.get("out") or None,
                story=payload.get("story") or None,
                presentation=payload.get("presentation_spec") or None,
                profile=profile,
                technical=bool(payload.get("technical", False)),
                capture=bool(payload.get("capture", True)),
                width=width,
            )
        else:
            manifest = await asyncio.to_thread(
                service.build_report,
                session=payload.get("session") or None,
                out=payload.get("out") or None,
                story=payload.get("story") or None,
                width=width,
                shots=shots and service.shots_available(),
            )
    except DebriefError as exc:
        # Missing/unknown session, unreadable transcript, bad story, no browser:
        # all are the request's problem, not the gateway's.
        return _err(str(exc), 400)
    except Exception as exc:  # noqa: BLE001 — never kill the gateway loop
        _log.warning("debrief build route: %s", exc)
        return _err(f"{type(exc).__name__}: {exc}", 500)
    return _ok(manifest)


def register(app: "web.Application") -> None:
    """Mount the Debrief deck routes, gated on the ``debrief`` module."""
    from navig.modules.gate import requires_module

    gate = requires_module("debrief")
    router = app.router
    router.add_get("/api/deck/debrief", gate(_local_only(handle_list)))
    router.add_post("/api/deck/debrief/build", gate(_local_only(handle_build)))
    router.add_get("/api/deck/debrief/{id}/html", gate(_local_only(handle_html)))
    router.add_get(
        "/api/deck/debrief/{id}/presentation", gate(_local_only(handle_presentation))
    )
    router.add_get("/api/deck/debrief/{id}", gate(_local_only(handle_get)))
