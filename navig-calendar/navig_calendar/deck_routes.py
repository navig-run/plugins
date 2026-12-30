"""Calendar deck routes — the API NAVIG OS and the Mini App talk to.

    GET    /api/deck/calendar/state                       calendars + settings + health, one call
    GET    /api/deck/calendar/calendars
    PATCH  /api/deck/calendar/calendars/{id}              {name?, color?, actionable?, notify?, visible?, shared?, scope?}
    DELETE /api/deck/calendar/calendars/{id}
    GET    /api/deck/calendar/occurrences                 ?from=YYYY-MM-DD &to=YYYY-MM-DD &calendar=<id>
    GET    /api/deck/calendar/occurrences/{key}           one entry with history, prepared work, notifications
    POST   /api/deck/calendar/occurrences/{key}/act       {action, value?, revision?, surface?}
    POST   /api/deck/calendar/occurrences/{key}/help      {minutes?}
    POST   /api/deck/calendar/events                      {title, start, end?, all_day?, calendar_id?, idempotency_key?}
    PATCH  /api/deck/calendar/events/{id}
    DELETE /api/deck/calendar/events/{id}
    POST   /api/deck/calendar/import/preview              {filename, content, calendar_id?}  — writes nothing
    POST   /api/deck/calendar/import/commit               {token, name?, actionable?, notify?, remove_missing?}
    GET    /api/deck/calendar/import/batches
    POST   /api/deck/calendar/import/{batch}/rollback
    GET    /api/deck/calendar/prefs
    PATCH  /api/deck/calendar/prefs                       {…, revision?}
    POST   /api/deck/calendar/test                        one test message to yourself
    POST   /api/deck/calendar/dry-run                     {at?}  what would be sent — sends nothing
    GET    /api/deck/calendar/activity                    recent notifications and their outcomes
    GET    /api/deck/calendar/notes · POST · DELETE /notes/{id} · DELETE /notes

Envelope ``{"ok": true, "data": …}`` / ``{"ok": false, "error": …, "code": …}``.

Every route is OWNER-ONLY and resolves the principal on the server
(:mod:`navig_calendar.identity`); a body can never name whose calendar it wants. A file is
sent as JSON text, not as a multipart upload, so the same request works against a local
brain and a linked remote one (the OS refuses uploads to a linked brain).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import socket
from datetime import date, datetime
from typing import Any

try:
    from aiohttp import web
except ImportError:  # pragma: no cover - the routes only exist inside the gateway
    web = None  # type: ignore[assignment]

from navig_calendar import agenda, coaching, identity, timecalc, watcher
from navig_calendar.i18n import language_for, t

logger = logging.getLogger(__name__)

MODULE = "calendar"
MAX_IMPORT_BYTES = 6 * 1024 * 1024
_PRINCIPAL = "calendar_principal"


def _ok(data: Any, status: int = 200) -> "web.Response":
    return web.json_response({"ok": True, "data": data}, status=status)


def _err(message: str, status: int = 400, code: str = "bad_request", **extra: Any) -> "web.Response":
    return web.json_response({"ok": False, "error": message, "code": code, **extra}, status=status)


async def _run(fn: Any, *args: Any, **kwargs: Any) -> Any:
    return await asyncio.get_running_loop().run_in_executor(None, lambda: fn(*args, **kwargs))


async def _json(request: "web.Request") -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - an unreadable body is an empty one; fields are validated below
        return {}
    return body if isinstance(body, dict) else {}


def _module_on() -> bool:
    try:
        from navig.modules.registry import get_registry  # noqa: PLC0415

        return bool(get_registry().is_enabled(MODULE))
    except Exception:  # noqa: BLE001 - an unreadable module state is "off": off means off
        return False


def _guard(handler: Any) -> Any:
    """Module switch + owner check + one place that maps the service's errors to HTTP."""

    async def wrapped(request: "web.Request") -> "web.Response":
        if not _module_on():
            return _err("the Calendar module is switched off", 404, "module_off")
        principal = identity.principal_for_deck(request)
        if principal is None:
            return _err("forbidden", 403, "forbidden")
        request[_PRINCIPAL] = principal
        try:
            return await handler(request)
        except agenda.Conflict as exc:
            return _err(str(exc), 409, exc.code, current=exc.current)
        except agenda.NotFound as exc:
            return _err(str(exc), 404, exc.code)
        except agenda.Forbidden as exc:
            return _err(str(exc), 403, exc.code)
        except agenda.CalendarError as exc:
            return _err(str(exc), 400, exc.code)
        except Exception:  # noqa: BLE001
            logger.exception("calendar route %s failed", request.path)
            return _err("internal error", 500, "internal")

    wrapped.__name__ = handler.__name__
    return wrapped


def _day(raw: str | None, default: date) -> date:
    if not raw:
        return default
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError as exc:
        raise agenda.CalendarError(f"unreadable date: {raw!r}") from exc


def _health(principal: str) -> dict[str, Any]:
    """What is running, where, and what happened last — said plainly, including the gaps."""
    from navig_calendar import outbound  # noqa: PLC0415
    from navig_calendar.store import get_store  # noqa: PLC0415

    engine_running = False
    try:
        from navig.agent.proactive.engine import get_proactive_engine  # noqa: PLC0415

        engine_running = bool(get_proactive_engine().running)
    except Exception:  # noqa: BLE001
        logger.debug("calendar: proactive engine state unreadable", exc_info=True)
    store = get_store()
    recent = store.recent_intents(principal, 20)
    last_ok = next((i for i in recent if i["state"] in ("accepted", "recorded")), None)
    last_bad = next((i for i in recent if i["state"] in ("failed", "ambiguous")), None)
    settings = agenda.get_prefs(principal)
    try:
        upcoming = watcher.next_delivery(principal)
    except Exception:  # noqa: BLE001
        logger.debug("calendar: next delivery could not be computed", exc_info=True)
        upcoming = None
    return {
        "brain": {"host": socket.gethostname(), "zone": timecalc.system_zone_name()},
        "watcher": {
            "running": engine_running,
            "last_tick": store.kv_get(principal, "last_tick") or None,
            "error": watcher.status().get("error"),
        },
        "delivery": outbound.delivery_health(),
        "plan": agenda.plan_span(principal),
        "next": upcoming,
        "last_success": {"at": last_ok["created_at"], "kind": last_ok["kind"], "state": last_ok["state"]} if last_ok else None,
        "last_problem": {
            "at": last_bad["created_at"], "kind": last_bad["kind"], "state": last_bad["state"],
            "detail": (last_bad["outcomes"].get("telegram") or {}).get("detail", ""),
        } if last_bad else None,
        "ai": _ai_available() if settings["mode"] in ("coach", "coach_research") else None,
    }


def _ai_available() -> bool:
    try:
        from navig.agent.proactive import agenda_coach  # noqa: PLC0415

        return bool(agenda_coach.available())
    except Exception:  # noqa: BLE001
        return False


# ── handlers ─────────────────────────────────────────────────────────────────


@_guard
async def state(request: "web.Request") -> "web.Response":
    principal = request[_PRINCIPAL]
    return _ok(
        {
            "calendars": await _run(agenda.calendars, principal),
            "prefs": await _run(agenda.get_prefs, principal),
            "health": await _run(_health, principal),
        }
    )


@_guard
async def calendars_list(request: "web.Request") -> "web.Response":
    return _ok(await _run(agenda.calendars, request[_PRINCIPAL]))


@_guard
async def calendar_patch(request: "web.Request") -> "web.Response":
    body = await _json(request)
    return _ok(await _run(agenda.update_calendar, request[_PRINCIPAL], request.match_info["id"], body))


@_guard
async def calendar_delete(request: "web.Request") -> "web.Response":
    await _run(agenda.remove_calendar, request[_PRINCIPAL], request.match_info["id"])
    _wake()
    return _ok({"removed": True})


@_guard
async def occurrences_list(request: "web.Request") -> "web.Response":
    principal = request[_PRINCIPAL]
    tz = agenda.user_zone(principal)
    today = datetime.now(tz).date()
    first = _day(request.query.get("from"), today)
    last = _day(request.query.get("to"), first)
    calendar = request.query.get("calendar") or None
    items = await _run(
        agenda.occurrences, principal, first, last, calendar_ids=[calendar] if calendar else None
    )
    return _ok({"from": first.isoformat(), "to": last.isoformat(), "today": today.isoformat(), "items": items})


@_guard
async def occurrence_get(request: "web.Request") -> "web.Response":
    return _ok(await _run(agenda.occurrence, request[_PRINCIPAL], request.match_info["key"]))


@_guard
async def occurrence_act(request: "web.Request") -> "web.Response":
    body = await _json(request)
    action = str(body.get("action") or "")
    revision = body.get("revision")
    surface = str(body.get("surface") or "os")
    if surface not in ("os", "feed", "miniapp"):
        surface = "os"
    item = await _run(
        agenda.act, request[_PRINCIPAL], request.match_info["key"], action,
        surface=surface, value=body.get("value"),
        expected_revision=int(revision) if isinstance(revision, (int, float)) else None,
    )
    return _ok(item)


@_guard
async def occurrence_help(request: "web.Request") -> "web.Response":
    """"Help me" from the OS: a checklist from the entry's own description, or — given a
    time budget — one step that fits, with the rest kept on the entry as a proposal."""
    from navig_calendar.store import get_store  # noqa: PLC0415

    principal, key = request[_PRINCIPAL], request.match_info["key"]
    body = await _json(request)
    item = await _run(agenda.occurrence, principal, key, detail=False)
    lang = language_for(agenda.get_prefs(principal))
    minutes = body.get("minutes")
    store = get_store()
    if isinstance(minutes, (int, float)) and 1 <= int(minutes) <= 600:
        step, rest = coaching.trim_for(item, int(minutes))
        if rest:
            await _run(agenda.act, principal, key, "next_step", surface="os", value="; ".join(rest)[:500])
        store.add_history(principal, key, "os", "help", {"kind": "step", "minutes": int(minutes)})
        return _ok({"kind": "step", "step": step, "rest": rest, "message": t("help.five", lang, minutes=int(minutes), step=step)})
    prepared = coaching.checklist(item)
    if prepared is None:
        return _ok({"kind": "question", "message": t("help.none", lang)})
    if not any(p["kind"] == "checklist" for p in store.prepared_for(principal, key)):
        store.add_prepared(principal, key, prepared)
        store.add_history(principal, key, "os", "help", {"kind": "checklist"})
    return _ok({"kind": "checklist", "prepared": store.prepared_for(principal, key)})


@_guard
async def event_create(request: "web.Request") -> "web.Response":
    body = await _json(request)
    item = await _run(
        agenda.create_event, request[_PRINCIPAL], body, idempotency_key=str(body.get("idempotency_key") or "")[:80]
    )
    _wake()
    return _ok(item, 201)


@_guard
async def event_patch(request: "web.Request") -> "web.Response":
    return _ok(await _run(agenda.update_event, request[_PRINCIPAL], request.match_info["id"], await _json(request)))


@_guard
async def event_delete(request: "web.Request") -> "web.Response":
    await _run(agenda.delete_event, request[_PRINCIPAL], request.match_info["id"])
    return _ok({"removed": True})


@_guard
async def import_preview(request: "web.Request") -> "web.Response":
    if (request.content_length or 0) > MAX_IMPORT_BYTES * 2:
        return _err("the file is too large", 413, "too_large")
    body = await _json(request)
    content = body.get("content")
    if isinstance(body.get("content_base64"), str):
        try:
            content = base64.b64decode(body["content_base64"], validate=True)
        except ValueError:
            return _err("unreadable file content", 400)
    if not isinstance(content, (str, bytes)) or not content:
        return _err("send the file's text as `content`", 400)
    if len(content) > MAX_IMPORT_BYTES:
        return _err("the file is too large", 413, "too_large")
    preview = await _run(
        agenda.preview_import, request[_PRINCIPAL], content, str(body.get("filename") or "")[:200],
        calendar_id=str(body.get("calendar_id") or "") or None,
    )
    return _ok(preview)


@_guard
async def import_commit(request: "web.Request") -> "web.Response":
    body = await _json(request)
    token = str(body.get("token") or "")
    if not token:
        return _err("a preview token is required", 400)
    batch = await _run(
        agenda.commit_import, request[_PRINCIPAL], token,
        name=str(body["name"]) if body.get("name") else None,
        actionable=bool(body["actionable"]) if "actionable" in body else None,
        notify=bool(body["notify"]) if "notify" in body else None,
        remove_missing=bool(body.get("remove_missing")),
    )
    _wake()
    return _ok(batch, 201)


@_guard
async def import_batches(request: "web.Request") -> "web.Response":
    return _ok(await _run(agenda.batches, request[_PRINCIPAL], request.query.get("calendar") or None))


@_guard
async def import_rollback(request: "web.Request") -> "web.Response":
    return _ok(await _run(agenda.rollback_import, request[_PRINCIPAL], request.match_info["batch"]))


@_guard
async def prefs_get(request: "web.Request") -> "web.Response":
    return _ok(await _run(agenda.get_prefs, request[_PRINCIPAL]))


@_guard
async def prefs_patch(request: "web.Request") -> "web.Response":
    body = await _json(request)
    revision = body.pop("revision", None)
    updated = await _run(
        agenda.set_prefs, request[_PRINCIPAL], body,
        expected_revision=int(revision) if isinstance(revision, (int, float)) else None,
    )
    _wake()
    return _ok(updated)


@_guard
async def send_test(request: "web.Request") -> "web.Response":
    """One clearly labelled test message to the owner — the Feed, and Telegram when on."""
    from navig_calendar import compose  # noqa: PLC0415
    from navig_calendar.store import get_store, new_id  # noqa: PLC0415

    principal = request[_PRINCIPAL]
    settings = agenda.get_prefs(principal)
    lang = language_for(settings)
    now = datetime.now(timecalc.zone("UTC"))
    message = compose.Message("test", t("test.title", lang), [t("test.body", lang)], reason="You asked for a test message.")
    intent = get_store().claim_intent(
        principal,
        {
            "kind": "test", "logical_key": f"test:{new_id()}", "due_at": timecalc.to_utc_iso(now),
            "local_date": now.astimezone(timecalc.zone(settings["timezone_effective"])).date().isoformat(),
            "reason": message.reason, "title": message.title, "body": message.body,
        },
    )
    sent = await watcher._send(principal, intent or {}, message, settings, feed_only=False, now=now)  # noqa: SLF001
    return _ok({"state": sent.get("state"), "outcomes": sent.get("outcomes")})


@_guard
async def dry_run(request: "web.Request") -> "web.Response":
    principal = request[_PRINCIPAL]
    body = await _json(request)
    at = None
    if body.get("at"):
        tz = agenda.user_zone(principal)
        try:
            parsed = datetime.fromisoformat(str(body["at"]))
        except ValueError:
            return _err("`at` is a date and time like 2027-01-04T09:00", 400)
        at = parsed.astimezone(timecalc.zone("UTC")) if parsed.tzinfo else timecalc.to_instant(parsed, tz)
    return _ok({"at": timecalc.to_utc_iso(at) if at else None, "would_send": await _run(watcher.dry_run, principal, at)})


@_guard
async def activity(request: "web.Request") -> "web.Response":
    from navig_calendar.store import get_store  # noqa: PLC0415

    rows = get_store().recent_intents(request[_PRINCIPAL], 40)
    return _ok(
        [
            {
                "id": r["id"], "kind": r["kind"], "state": r["state"], "at": r["created_at"],
                "local_date": r["local_date"], "title": r["title"], "reason": r["reason"],
                "outcomes": r["outcomes"], "attempts": r["attempts"],
            }
            for r in rows
        ]
    )


@_guard
async def notes_list(request: "web.Request") -> "web.Response":
    return _ok(await _run(agenda.notes, request[_PRINCIPAL]))


@_guard
async def notes_add(request: "web.Request") -> "web.Response":
    body = await _json(request)
    return _ok(
        await _run(agenda.add_note, request[_PRINCIPAL], str(body.get("kind") or "note"), str(body.get("text") or ""), str(body.get("key") or "")),
        201,
    )


@_guard
async def notes_delete(request: "web.Request") -> "web.Response":
    await _run(agenda.forget_note, request[_PRINCIPAL], request.match_info["id"])
    return _ok({"removed": True})


@_guard
async def notes_clear(request: "web.Request") -> "web.Response":
    return _ok({"removed": await _run(agenda.forget_everything, request[_PRINCIPAL])})


def _wake() -> None:
    """A source or a setting changed: make sure the watcher is running (first import after
    boot starts it; nothing else has to be restarted)."""
    try:
        from navig.agent.proactive.engine import ensure_running  # noqa: PLC0415

        ensure_running()
    except Exception:  # noqa: BLE001 - an older core without the seam still serves the agenda
        logger.debug("calendar: could not wake the proactive engine", exc_info=True)


def register(app: Any) -> None:
    base = "/api/deck/calendar"
    router = app.router
    # Literal paths before the {key}/{id} ones.
    router.add_get(f"{base}/state", state)
    router.add_get(f"{base}/calendars", calendars_list)
    router.add_patch(f"{base}/calendars/{{id}}", calendar_patch)
    router.add_delete(f"{base}/calendars/{{id}}", calendar_delete)
    router.add_get(f"{base}/occurrences", occurrences_list)
    router.add_post(f"{base}/occurrences/{{key}}/act", occurrence_act)
    router.add_post(f"{base}/occurrences/{{key}}/help", occurrence_help)
    router.add_get(f"{base}/occurrences/{{key}}", occurrence_get)
    router.add_post(f"{base}/events", event_create)
    router.add_patch(f"{base}/events/{{id}}", event_patch)
    router.add_delete(f"{base}/events/{{id}}", event_delete)
    router.add_post(f"{base}/import/preview", import_preview)
    router.add_post(f"{base}/import/commit", import_commit)
    router.add_get(f"{base}/import/batches", import_batches)
    router.add_post(f"{base}/import/{{batch}}/rollback", import_rollback)
    router.add_get(f"{base}/prefs", prefs_get)
    router.add_patch(f"{base}/prefs", prefs_patch)
    router.add_post(f"{base}/test", send_test)
    router.add_post(f"{base}/dry-run", dry_run)
    router.add_get(f"{base}/activity", activity)
    router.add_get(f"{base}/notes", notes_list)
    router.add_post(f"{base}/notes", notes_add)
    router.add_delete(f"{base}/notes/{{id}}", notes_delete)
    router.add_delete(f"{base}/notes", notes_clear)
