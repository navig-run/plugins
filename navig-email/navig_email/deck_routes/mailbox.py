"""Deck routes for the Email app's Inbox and Compose tabs."""

from __future__ import annotations

import asyncio

from navig_email.deck_routes.mailroom import _body, _err, _job_public, _ok, web


async def handle_search(request: "web.Request") -> "web.Response":
    from navig_email import mailbox

    q = request.query
    try:
        limit = int(q.get("limit") or 25)
    except ValueError:
        return _err("limit must be an integer")
    try:
        return _ok(await mailbox.search(q.get("q") or "", q.get("account") or "", limit))
    except mailbox.MailboxError as exc:
        return _err(str(exc))


async def handle_compose(request: "web.Request") -> "web.Response":
    from navig_email import mailbox, outbox as ob

    b = await _body(request)
    fields = {k: str(b.get(k) or "") for k in ("account", "to", "cc", "subject", "body")}
    try:
        job = await asyncio.to_thread(lambda: mailbox.compose(**fields, actor="user:os"))
    except (mailbox.MailboxError, ob.OutboxError) as exc:
        return _err(str(exc))
    return _ok({"job": _job_public(job)})


def register(app: "web.Application", gate) -> None:
    app.router.add_get("/api/deck/email/mailbox/search", gate(handle_search))
    app.router.add_post("/api/deck/email/mailbox/compose", gate(handle_compose))
