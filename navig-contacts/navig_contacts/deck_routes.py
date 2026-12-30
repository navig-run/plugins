"""Deck API for browsing contact books — read-only.

Routes live under ``/api/deck/contacts/*`` and are gated on the ``contacts``
module (403 ``module_disabled`` when it is off). The deck's auth middleware
covers them like every other ``/api/deck`` route; they are **not** local-only,
because the desktop OS reaches the brain over the network.

``?book=`` picks the book: ``global`` (the default, what message dispatch reads)
or a space name. Every request opens its own read-only connection, so two books
can be browsed at once and a missing book is never created.

The editable alias→route CRUD stays at ``/api/deck/messages/contacts`` in core.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:  # pragma: no cover - the gateway always has aiohttp
    from aiohttp import web

_log = logging.getLogger(__name__)


def _ok(data: Any):
    from aiohttp import web

    return web.json_response({"ok": True, "data": data})


def _err(msg: str, status: int, **extra: Any):
    from aiohttp import web

    return web.json_response({"ok": False, "error": msg, **extra}, status=status)


def _int(value: str | None, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except ValueError:
        return default


async def _with_book(request: "web.Request", fn: Callable[[sqlite3.Connection], Any]):
    """Open the requested book read-only, run ``fn`` off the loop, shape errors."""
    from navig_contacts.engine import browse

    def run() -> Any:
        path = browse.book_for(request.query.get("book") or None)
        conn = browse.open_book_readonly(path)
        try:
            return fn(conn)
        finally:
            conn.close()

    try:
        return await asyncio.to_thread(run)
    except browse.BookNotFound as exc:
        raise _Respond(_err(str(exc), 404, code="book_not_found")) from exc
    except ValueError as exc:
        raise _Respond(_err(str(exc), 400, code="bad_request")) from exc
    except sqlite3.Error as exc:
        _log.warning("contacts deck route: %s", exc)
        raise _Respond(_err(f"contact book unreadable: {exc}", 500, code="book_error")) from exc


class _Respond(Exception):
    def __init__(self, response: "web.Response"):
        super().__init__("respond")
        self.response = response


def _handler(fn):
    async def wrapped(request: "web.Request") -> "web.Response":
        try:
            return await fn(request)
        except _Respond as r:
            return r.response

    wrapped.__name__ = fn.__name__
    return wrapped


@_handler
async def handle_books(request: "web.Request") -> "web.Response":
    from navig_contacts.engine import browse

    try:
        books = await asyncio.to_thread(browse.list_books)
    except Exception as exc:  # noqa: BLE001 — never 500 the gateway loop unshaped
        _log.warning("contacts books route: %s", exc)
        return _err(f"{type(exc).__name__}: {exc}", 500)
    return _ok({"books": books})


@_handler
async def handle_stats(request: "web.Request") -> "web.Response":
    from navig_contacts.engine import browse

    return _ok(await _with_book(request, browse.stats))


@_handler
async def handle_people(request: "web.Request") -> "web.Response":
    from navig_contacts.engine import browse

    q = request.query
    tier = q.get("tier") or None
    offset = _int(q.get("offset"), 0)
    limit = _int(q.get("limit"), 50)
    return _ok(await _with_book(request, lambda conn: browse.list_page(
        conn, tier=tier, q=q.get("q"), offset=offset, limit=limit)))


@_handler
async def handle_person(request: "web.Request") -> "web.Response":
    from navig_contacts.engine import browse

    alias = request.match_info.get("alias", "")
    found = await _with_book(request, lambda conn: browse.detail(conn, alias))
    if found is None:
        return _err(f"contact @{alias.lstrip('@')} not found", 404, code="not_found")
    return _ok(found)


def register(app: "web.Application") -> None:
    """Mount the contact-browsing routes, gated on the ``contacts`` module."""
    from navig.modules.gate import requires_module

    gate = requires_module("contacts")
    router = app.router
    router.add_get("/api/deck/contacts/books", gate(handle_books))
    router.add_get("/api/deck/contacts/stats", gate(handle_stats))
    router.add_get("/api/deck/contacts/people", gate(handle_people))
    router.add_get("/api/deck/contacts/people/{alias}", gate(handle_person))
