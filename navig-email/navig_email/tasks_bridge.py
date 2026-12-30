"""Mail watch → navig-tasks bridge: hand new mail to the tasks engine.

The mail watch owns *delivery* (what is new, what a rule labelled); the tasks
engine owns *matching and idempotency*. This module is the seam between them: it
maps a shaped Gmail message onto the small event shape ``engine.ingest_event``
reads, and it never lets tasks availability change the outcome of a watch pass.

In-process is the default and the preferred path. The tasks store is SQLite with
``INSERT OR IGNORE`` claims, so a watch running in a CLI process and one running
inside the daemon share the same durable claim table — there is nothing for an
HTTP hop to add, and no daemon has to be running. A *split install* (watch
interpreter without the plugin, daemon with it) can opt into the gateway bridge
with ``NAVIG_EMAIL_TASKS_HTTP=1``; it is off by default so a watch never touches
the network for tasks.

The payload is deliberately smaller than a shaped message: only the fields an
``email`` trigger matcher reads (``from``, ``subject``, ``labels``, ``snippet``,
``body``, the stable message id, ``received_at``). No attachments, no headers, no
recipients. Bodies are clipped, and the engine redacts everything it stores.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

logger = logging.getLogger("navig_email")

#: How much of a message body a trigger may match on. A Gmail body can be huge;
#: a trigger only ever needs the opening of it, and the engine stores no body.
MAX_BODY_CHARS = 2000

#: Opt-in HTTP fallback for a watch interpreter that cannot import navig-tasks.
HTTP_FALLBACK_ENV = "NAVIG_EMAIL_TASKS_HTTP"
_GATEWAY_TIMEOUT = 5.0


def event_messages(shaped: Any) -> list[dict[str, Any]]:
    """Shaped mail → the engine's email event payload (stable, minimal, no junk)."""
    if not isinstance(shaped, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for message in shaped:
        if not isinstance(message, dict):
            continue
        mid = str(message.get("id") or message.get("message_id") or "").strip()
        if not mid:
            # Without a source id the engine would have to hash the payload, and a
            # re-shaped message could then fire twice. Drop it instead.
            continue
        raw_labels = message.get("labels")
        labels = (
            [str(label) for label in raw_labels if str(label).strip()]
            if isinstance(raw_labels, (list, tuple))
            else []
        )
        out.append(
            {
                "id": mid,
                "message_id": str(message.get("message_id") or ""),
                "from": str(message.get("from") or ""),
                "subject": str(message.get("subject") or ""),
                "labels": labels,
                "snippet": str(message.get("snippet") or ""),
                "body": str(message.get("body") or "")[:MAX_BODY_CHARS],
                "received_at": str(message.get("received_at") or message.get("date") or ""),
            }
        )
    return out


def http_fallback_enabled() -> bool:
    return str(os.environ.get(HTTP_FALLBACK_ENV, "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


async def publish(
    shaped: Any,
    *,
    store: Any = None,
    now: Any = None,
    config: dict[str, Any] | None = None,
    http_fallback: bool | None = None,
) -> dict[str, Any]:
    """Deliver one watch pass's messages to the engine. Always returns a report.

    ``store``/``now``/``config`` exist for tests and for a caller that already owns
    an engine store; the watch passes only ``shaped``.
    """
    messages = event_messages(shaped)
    if not messages:
        return {"status": "empty", "messages": 0, "fired": 0, "skipped": 0}

    try:
        engine = _engine_module()
    except ImportError as exc:
        use_http = http_fallback if http_fallback is not None else http_fallback_enabled()
        if use_http:
            report = await _post_gateway(messages)
            report["reason"] = f"navig-tasks is not importable here ({exc}); gateway bridge"
            return report
        return {
            "status": "unavailable",
            "messages": len(messages),
            "fired": 0,
            "skipped": 0,
            "reason": f"navig-tasks is not installed ({exc})",
        }

    try:
        tasks_store = store if store is not None else _default_store()
        result = await engine.ingest_event(
            tasks_store, "email", {"messages": messages}, now=now, config=config
        )
    except Exception as exc:  # noqa: BLE001 — a tasks fault must never fail the mail pass
        logger.warning("navig-email: tasks bridge failed: %s", exc)
        return {
            "status": "error",
            "messages": len(messages),
            "fired": 0,
            "skipped": 0,
            "reason": f"{type(exc).__name__}: {exc}",
        }
    return {"status": "in-process", "messages": len(messages), **result}


def _engine_module() -> Any:
    """Lazy import seam (monkeypatched in tests to simulate an absent plugin)."""
    from navig_tasks import engine

    return engine


def _default_store() -> Any:
    from navig_tasks.store import get_store

    return get_store()


async def _post_gateway(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """POST the batch to a daemon that has navig-tasks; failure is a report, not a raise."""
    try:
        import requests

        from navig.gateway_client import (
            gateway_base_url,
            gateway_request_headers,
            unwrap_envelope,
        )
    except Exception as exc:  # noqa: BLE001 — standalone core, no gateway client
        return {
            "status": "unavailable",
            "messages": len(messages),
            "fired": 0,
            "skipped": 0,
            "reason": f"the gateway client is unavailable ({exc})",
        }
    url = f"{gateway_base_url()}/api/deck/tasks/events"

    def _call():
        return requests.post(
            url,
            headers=gateway_request_headers(),
            json={"kind": "email", "messages": messages},
            timeout=_GATEWAY_TIMEOUT,
        )

    try:
        response = await asyncio.to_thread(_call)
    except Exception as exc:  # noqa: BLE001 — a stopped gateway is the normal case
        return {
            "status": "unavailable",
            "messages": len(messages),
            "fired": 0,
            "skipped": 0,
            "reason": f"gateway is not reachable ({exc})",
        }
    if response.status_code != 200:
        return {
            "status": "unavailable",
            "messages": len(messages),
            "fired": 0,
            "skipped": 0,
            "reason": f"gateway answered HTTP {response.status_code}",
        }
    try:
        data = unwrap_envelope(response.json())
    except ValueError:
        return {
            "status": "unavailable",
            "messages": len(messages),
            "fired": 0,
            "skipped": 0,
            "reason": "gateway answered something that is not JSON",
        }
    return {
        "status": "gateway",
        "messages": len(messages),
        **(data if isinstance(data, dict) else {}),
    }


__all__ = [
    "HTTP_FALLBACK_ENV",
    "MAX_BODY_CHARS",
    "event_messages",
    "http_fallback_enabled",
    "publish",
]
