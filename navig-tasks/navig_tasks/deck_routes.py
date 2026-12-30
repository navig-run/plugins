"""Deck API — ``/api/deck/tasks/*`` for the Tasks app and external bridges.

Every handler is a thin async wrapper over the engine/store/review modules; the
envelope is the deck's: ``{"ok": true, "data": ...}`` or
``{"ok": false, "error": "...", "code": "..."}``. Every route is gated on the
``tasks`` module via ``requires_module`` (live on/off, fails closed).

The webhook and event routes are the bridge surface: a mail watch can POST the
messages it just fetched instead of the engine polling the mailbox.
"""

from __future__ import annotations

import json
import logging
from typing import Any

try:
    from aiohttp import web
except ImportError:  # pragma: no cover — the plugin imports fine without a daemon
    web = None  # type: ignore[assignment]

from .engine import TasksError

logger = logging.getLogger(__name__)

BASE = "/api/deck/tasks"


def _ok(data: object, status: int = 200) -> "web.Response":
    return web.json_response({"ok": True, "data": data}, status=status)


def _err(message: str, status: int = 500, *, code: str | None = None,
         details: Any = None) -> "web.Response":
    payload: dict[str, Any] = {"ok": False, "error": message}
    if code:
        payload["code"] = code
    if details is not None:
        payload["details"] = details
    return web.json_response(payload, status=status)


async def _body(request: "web.Request") -> dict[str, Any]:
    try:
        payload = await request.json()
        return payload if isinstance(payload, dict) else {}
    except Exception:  # noqa: BLE001 — an empty body is a valid read
        return {}


def _store():
    from .store import get_store

    return get_store()


def _svc():
    from . import engine

    return engine


def _review():
    from . import review

    return review


def _actions():
    from . import actions

    return actions


def _campaigns():
    from . import campaign

    return campaign


def _handle_errors(fn):
    async def wrapped(request: "web.Request") -> "web.Response":
        try:
            return await fn(request)
        except KeyError as exc:
            return _err(str(exc).strip("'"), 404, code="not_found")
        except PermissionError as exc:
            return _err(str(exc), 403, code="not_permitted")
        except (TasksError, ValueError) as exc:
            return _err(str(exc), 422, code="validation_failed")
        except Exception as exc:  # noqa: BLE001 — log, then report honestly
            logger.exception("tasks route failed: %s", getattr(fn, "__name__", "handler"))
            return _err(str(exc) or "internal error", 500, code="internal_error")

    wrapped.__name__ = getattr(fn, "__name__", "handler")
    return wrapped


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def _flag(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _bool_value(value: Any) -> bool:
    """JSON booleans stay booleans; a string "false" is not truthy."""
    return _flag(value) if isinstance(value, str) else bool(value)


# ── overview & projects ─────────────────────────────────────────────────────


@_handle_errors
async def handle_overview(request: "web.Request") -> "web.Response":
    return _ok(_svc().overview(_store()))


@_handle_errors
async def handle_projects(request: "web.Request") -> "web.Response":
    store = _store()
    _svc().sync_projects(store)
    rows = []
    for project in store.list_projects():
        rows.append(
            {
                **project,
                "open": store.count_tasks(project_id=project["id"], status="open"),
                "snoozed": store.count_tasks(project_id=project["id"], status="snoozed"),
            }
        )
    return _ok({"projects": rows})


@_handle_errors
async def handle_project_create(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    title = str(payload.get("title") or payload.get("id") or "").strip()
    if not title:
        raise ValueError("a project needs a title")
    row = _svc().ensure_project(_store(), title)
    return _ok({"project": row}, status=201)


# ── tasks ───────────────────────────────────────────────────────────────────


@_handle_errors
async def handle_tasks(request: "web.Request") -> "web.Response":
    store = _store()
    project = request.query.get("project") or None
    project_id = _svc().ensure_project(store, project)["id"] if project else None
    campaign_ref = request.query.get("campaign") or None
    campaign_id = (
        _campaigns().require_campaign(store, campaign_ref)["id"] if campaign_ref else None
    )
    status = request.query.get("status") or None
    if not status and not _flag(request.query.get("all")):
        status = ("open", "snoozed")
    rows = store.list_tasks(
        project_id=project_id,
        campaign_id=campaign_id,
        phase=request.query.get("phase") or None,
        status=status,
        include_done=_flag(request.query.get("all")),
        limit=_int(request.query.get("limit"), 200, 1, 1000),
    )
    return _ok({"tasks": rows, "count": len(rows)})


@_handle_errors
async def handle_task_create(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    project = str(payload.get("project") or payload.get("project_id") or "").strip()
    task = _svc().add_task(
        _store(),
        project=project,
        title=str(payload.get("title") or ""),
        notes=str(payload.get("notes") or ""),
        due=payload.get("due") or payload.get("due_at"),
        recurrence=str(payload.get("recurrence") or "once"),
        priority=payload.get("priority"),
        owner=str(payload.get("owner") or "me"),
        tags=payload.get("tags"),
        links=payload.get("links"),
        source=str(payload.get("source") or "deck"),
        campaign=payload.get("campaign") or payload.get("campaign_id") or None,
        phase=payload.get("phase") or None,
    )
    return _ok({"task": task}, status=201)


@_handle_errors
async def handle_task_get(request: "web.Request") -> "web.Response":
    store = _store()
    task = store.find_task(request.match_info["id"])
    if task is None:
        raise KeyError(f"task not found: {request.match_info['id']}")
    project = store.get_project(task["project_id"]) or {}
    events = [
        row
        for row in store.list_events(project_id=task["project_id"], limit=200)
        if row.get("task_id") == task["id"]
    ][:20]
    return _ok({"task": task, "project": project, "events": events})


@_handle_errors
async def handle_task_update(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    extras: dict[str, Any] = {}
    if "campaign" in payload or "campaign_id" in payload:
        extras["campaign"] = payload.get("campaign", payload.get("campaign_id"))
    if "phase" in payload:
        extras["phase"] = payload.get("phase")
    task = _svc().update_task(
        _store(),
        request.match_info["id"],
        title=payload.get("title"),
        notes=payload.get("notes"),
        due=payload.get("due") if "due" in payload else (
            payload.get("due_at") if "due_at" in payload else None
        ),
        priority=payload.get("priority"),
        owner=payload.get("owner"),
        tags=payload.get("tags"),
        links=payload.get("links"),
        **extras,
    )
    return _ok({"task": task})


@_handle_errors
async def handle_task_done(request: "web.Request") -> "web.Response":
    return _ok({"task": _svc().complete_task(_store(), request.match_info["id"])})


@_handle_errors
async def handle_task_snooze(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    return _ok(
        {
            "task": _svc().snooze_task(
                _store(),
                request.match_info["id"],
                duration=str(payload.get("for") or payload.get("duration") or "1d"),
            )
        }
    )


@_handle_errors
async def handle_task_delegate(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    return _ok(
        {
            "task": _svc().delegate_task(
                _store(), request.match_info["id"], note=str(payload.get("note") or "")
            )
        }
    )


@_handle_errors
async def handle_task_cancel(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    return _ok(
        {
            "task": _svc().cancel_task(
                _store(), request.match_info["id"], reason=str(payload.get("reason") or "")
            )
        }
    )


# ── triggers & actions ──────────────────────────────────────────────────────


@_handle_errors
async def handle_triggers(request: "web.Request") -> "web.Response":
    store = _store()
    project = request.query.get("project") or None
    project_id = _svc().ensure_project(store, project)["id"] if project else None
    rows = store.list_triggers(project_id=project_id)
    for row in rows:
        row["actions"] = store.list_actions(trigger_id=row["id"])
    return _ok({"triggers": rows})


@_handle_errors
async def handle_trigger_create(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    node = payload.get("config")
    if isinstance(node, str):
        node = json.loads(node)
    project = str(payload.get("project") or payload.get("project_id") or "").strip()
    trigger = _svc().add_trigger(
        _store(),
        project=project,
        kind=str(payload.get("kind") or ""),
        config=node if isinstance(node, dict) else {},
        schedule=payload.get("schedule"),
        enabled=bool(payload.get("enabled", True)),
        actions=payload.get("actions") if isinstance(payload.get("actions"), list) else None,
    )
    return _ok({"trigger": trigger}, status=201)


@_handle_errors
async def handle_trigger_run(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    result = await _svc().run_trigger_now(
        _store(), request.match_info["id"], dry_run=bool(payload.get("dry_run"))
    )
    return _ok(result)


@_handle_errors
async def handle_trigger_update(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    if "enabled" not in payload:
        raise ValueError("pass enabled: true or false")
    value = payload.get("enabled")
    enabled = (
        str(value).strip().lower() in {"1", "true", "yes", "on"}
        if isinstance(value, str)
        else bool(value)
    )
    store = _store()
    trigger = _svc().set_trigger_enabled(store, request.match_info["id"], enabled)
    trigger["actions"] = store.list_actions(trigger_id=trigger["id"])
    return _ok({"trigger": trigger})


@_handle_errors
async def handle_trigger_delete(request: "web.Request") -> "web.Response":
    trigger = _svc().remove_trigger(_store(), request.match_info["id"])
    return _ok({"removed": True, "trigger": trigger})


@_handle_errors
async def handle_actions(request: "web.Request") -> "web.Response":
    store = _store()
    trigger = request.query.get("trigger") or None
    trigger_id = None
    if trigger:
        row = store.find_trigger(trigger)
        if row is None:
            raise KeyError(f"no trigger matches {trigger!r}")
        trigger_id = row["id"]
    return _ok({"actions": store.list_actions(trigger_id=trigger_id)})


@_handle_errors
async def handle_action_create(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    node = payload.get("config")
    if isinstance(node, str):
        node = json.loads(node)
    action = _svc().add_action(
        _store(),
        trigger=str(payload.get("trigger") or payload.get("trigger_id") or ""),
        kind=str(payload.get("kind") or ""),
        config=node if isinstance(node, dict) else {},
        enabled=bool(payload.get("enabled", True)),
    )
    return _ok({"action": action}, status=201)


# ── campaigns ───────────────────────────────────────────────────────────────


@_handle_errors
async def handle_campaigns(request: "web.Request") -> "web.Response":
    rows = _campaigns().list_campaigns(
        _store(),
        project=request.query.get("project") or None,
        state=request.query.get("state") or None,
        limit=_int(request.query.get("limit"), 200, 1, 1000),
    )
    return _ok({"campaigns": rows, "count": len(rows)})


@_handle_errors
async def handle_campaign_create(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    node = payload.get("template")
    if isinstance(node, str):
        node = json.loads(node)
    phase_value = payload.get("phases") or payload.get("phases_list")
    budgets = payload.get("budgets") if isinstance(payload.get("budgets"), dict) else {}
    campaign = _campaigns().create_campaign(
        _store(),
        project=str(payload.get("project") or payload.get("project_id") or "").strip(),
        title=str(payload.get("title") or ""),
        goal=str(payload.get("goal") or payload.get("objective") or ""),
        phases=phase_value,
        budgets=budgets,
        tokens=payload.get("tokens") or 0,
        seconds=payload.get("seconds") or 0,
        failures=payload.get("failures") or 0,
        hours=payload.get("hours"),
        verify=payload.get("verify"),
        template=node,
        tasks=payload.get("tasks") or payload.get("task_ids"),
        campaign_id=payload.get("id") or payload.get("campaign_id"),
        workspace=payload.get("workspace"),
        start=_bool_value(payload.get("start")),
    )
    return _ok({"campaign": campaign}, status=201)


@_handle_errors
async def handle_campaign_get(request: "web.Request") -> "web.Response":
    return _ok(_campaigns().show_campaign(_store(), request.match_info["id"]))


@_handle_errors
async def handle_campaign_advance(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    result = _campaigns().advance_campaign(
        _store(),
        request.match_info["id"],
        command=payload.get("command") or None,
        timeout_seconds=_int(payload.get("timeout"), 120, 1, 3600),
    )
    return _ok(result)


@_handle_errors
async def handle_campaign_pause(request: "web.Request") -> "web.Response":
    return _ok({"campaign": _campaigns().pause_campaign(_store(), request.match_info["id"])})


@_handle_errors
async def handle_campaign_resume(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    result = _campaigns().resume_campaign(
        _store(), request.match_info["id"], force=_bool_value(payload.get("force"))
    )
    return _ok(result)


@_handle_errors
async def handle_campaign_checkpoint(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    result = _campaigns().record_checkpoint(
        _store(),
        request.match_info["id"],
        status=str(payload.get("status") or "in_progress"),
        done=payload.get("done"),
        next=payload.get("next"),
        evidence=payload.get("evidence"),
        risks=payload.get("risks"),
        round_no=payload.get("round") if payload.get("round") is not None else None,
    )
    return _ok(result)


@_handle_errors
async def handle_campaign_verify(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    result = _campaigns().verify_campaign(
        _store(),
        request.match_info["id"],
        command=payload.get("command") or None,
        timeout_seconds=_int(payload.get("timeout"), 120, 1, 3600),
    )
    return _ok(result)


@_handle_errors
async def handle_campaign_done(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    result = _campaigns().complete_campaign(
        _store(),
        request.match_info["id"],
        command=payload.get("command") or None,
        timeout_seconds=_int(payload.get("timeout"), 120, 1, 3600),
    )
    return _ok(result)


# ── review, approvals, log, tick ────────────────────────────────────────────


@_handle_errors
async def handle_review_get(request: "web.Request") -> "web.Response":
    project = request.query.get("project") or None
    return _ok(
        _review().review_digest(
            _store(), project=project, limit=_int(request.query.get("limit"), 12, 1, 20)
        )
    )


@_handle_errors
async def handle_review_post(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    result = await _review().send_review(
        _store(),
        project=payload.get("project") or None,
        limit=_int(payload.get("limit"), 12, 1, 20),
        chat=payload.get("chat") or None,
        dry_run=bool(payload.get("dry_run")),
    )
    return _ok(result)


@_handle_errors
async def handle_approvals(request: "web.Request") -> "web.Response":
    status = request.query.get("status") or "pending"
    rows = _store().list_approvals(
        status=None if status == "all" else status,
        limit=_int(request.query.get("limit"), 50, 1, 200),
    )
    return _ok({"approvals": [_actions().public_approval(row) for row in rows]})


@_handle_errors
async def handle_approve(request: "web.Request") -> "web.Response":
    approval = await _actions().approve(_store(), request.match_info["id"])
    return _ok({"approval": _actions().public_approval(approval)})


@_handle_errors
async def handle_reject(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    approval = _actions().reject(
        _store(), request.match_info["id"], reason=str(payload.get("reason") or "")
    )
    return _ok({"approval": _actions().public_approval(approval)})


@_handle_errors
async def handle_log(request: "web.Request") -> "web.Response":
    rows = _store().list_events(
        project_id=request.query.get("project") or None,
        kind=request.query.get("kind") or None,
        limit=_int(request.query.get("limit"), 50, 1, 500),
    )
    for row in rows:
        detail = row.get("detail")
        if isinstance(detail, str):
            try:
                row["detail"] = json.loads(detail)
            except ValueError:
                pass
    return _ok({"events": rows})


@_handle_errors
async def handle_tick(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    result = await _svc().tick(
        _store(),
        project=payload.get("project") or None,
        dry_run=bool(payload.get("dry_run")),
        ensure_schedule=bool(payload.get("ensure_schedule", True)),
    )
    return _ok(result)


@_handle_errors
async def handle_schedule(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    from . import schedule

    return _ok(
        schedule.ensure_review_schedule(
            time_text=payload.get("time") or None,
            force=bool(payload.get("force")),
        )
    )


# ── bridge surface ──────────────────────────────────────────────────────────


@_handle_errors
async def handle_webhook(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    secret = request.headers.get("X-Tasks-Secret", "") if getattr(request, "headers", None) else ""
    result = await _svc().fire_webhook(
        _store(), request.match_info["id"], payload, provided_secret=secret
    )
    return _ok(result)


@_handle_errors
async def handle_event(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    kind = str(payload.get("kind") or "email")
    result = await _svc().ingest_event(
        _store(),
        kind,
        payload,
        project=payload.get("project") or None,
    )
    return _ok(result)


# ── registration ────────────────────────────────────────────────────────────

_ROUTES: list[tuple[str, str, Any]] = [
    ("GET", "/overview", handle_overview),
    ("GET", "/projects", handle_projects),
    ("POST", "/projects", handle_project_create),
    ("GET", "/tasks", handle_tasks),
    ("POST", "/tasks", handle_task_create),
    ("GET", "/tasks/{id}", handle_task_get),
    ("PATCH", "/tasks/{id}", handle_task_update),
    ("POST", "/tasks/{id}/done", handle_task_done),
    ("POST", "/tasks/{id}/snooze", handle_task_snooze),
    ("POST", "/tasks/{id}/delegate", handle_task_delegate),
    ("POST", "/tasks/{id}/cancel", handle_task_cancel),
    ("GET", "/triggers", handle_triggers),
    ("POST", "/triggers", handle_trigger_create),
    ("PATCH", "/triggers/{id}", handle_trigger_update),
    ("DELETE", "/triggers/{id}", handle_trigger_delete),
    ("POST", "/triggers/{id}/run", handle_trigger_run),
    ("GET", "/actions", handle_actions),
    ("POST", "/actions", handle_action_create),
    ("GET", "/campaigns", handle_campaigns),
    ("POST", "/campaigns", handle_campaign_create),
    ("GET", "/campaigns/{id}", handle_campaign_get),
    ("POST", "/campaigns/{id}/advance", handle_campaign_advance),
    ("POST", "/campaigns/{id}/pause", handle_campaign_pause),
    ("POST", "/campaigns/{id}/resume", handle_campaign_resume),
    ("POST", "/campaigns/{id}/checkpoint", handle_campaign_checkpoint),
    ("POST", "/campaigns/{id}/verify", handle_campaign_verify),
    ("POST", "/campaigns/{id}/done", handle_campaign_done),
    ("GET", "/review", handle_review_get),
    ("POST", "/review", handle_review_post),
    ("GET", "/approvals", handle_approvals),
    ("POST", "/approvals/{id}/approve", handle_approve),
    ("POST", "/approvals/{id}/reject", handle_reject),
    ("GET", "/log", handle_log),
    ("POST", "/tick", handle_tick),
    ("POST", "/schedule", handle_schedule),
    ("POST", "/hooks/{id}", handle_webhook),
    ("POST", "/events", handle_event),
]


def register(app: "web.Application") -> None:
    """Mount every route, gated on the ``tasks`` module being enabled."""
    from navig.modules.gate import requires_module

    gate = requires_module("tasks")
    for method, suffix, handler in _ROUTES:
        path = f"{BASE}{suffix}"
        wrapped = gate(handler)
        if method == "GET":
            app.router.add_get(path, wrapped)
        elif method == "POST":
            app.router.add_post(path, wrapped)
        elif method == "PATCH":
            app.router.add_patch(path, wrapped)
        elif method == "DELETE":
            app.router.add_delete(path, wrapped)
    logger.debug("navig-tasks: %d routes mounted", len(_ROUTES))


def routes_snapshot() -> list[dict[str, str]]:
    """The route table as data — the CLI and a pinning test read this."""
    return [{"method": method, "path": f"{BASE}{suffix}"} for method, suffix, _ in _ROUTES]


def dump_routes() -> str:
    return json.dumps(routes_snapshot(), indent=2)


__all__ = ["BASE", "dump_routes", "register", "routes_snapshot"]
