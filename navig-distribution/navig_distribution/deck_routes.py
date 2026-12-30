"""Distribution deck API — the HTTP surface the NAVIG OS app calls.

Every handler is a thin async wrapper over :mod:`navig_distribution.service`;
the shape is the deck's: ``{"ok": true, "data": ...}`` or
``{"ok": false, "error": "...", "code": "..."}``. All routes are gated on the
``distribution`` module via ``requires_module`` (live on/off, fails closed).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

try:
    from aiohttp import web
except ImportError:  # pragma: no cover — the plugin imports fine without a daemon
    web = None  # type: ignore[assignment]

from .telegram_outreach import TelegramError

logger = logging.getLogger(__name__)

BASE = "/api/deck/distribution"


def _ok(data: object, status: int = 200) -> "web.Response":
    return web.json_response({"ok": True, "data": data}, status=status)


def _err(msg: str, status: int = 500, *, code: str | None = None,
         details: Any = None) -> "web.Response":
    payload: dict[str, Any] = {"ok": False, "error": msg}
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


async def _notify(request: "web.Request", what: str, payload: dict[str, Any]) -> None:
    """Best-effort `distribution_update` on /api/events (never raises).

    The OS app subscribes and remounts its views; without this a CLI or
    second-window mutation stays invisible until a manual reload (§10).
    """
    try:
        gw = request.app.get("gateway")
        queue = getattr(gw, "system_events", None) if gw else None
        if queue and hasattr(queue, "emit"):
            await queue.emit("distribution_update", {"what": what, **payload})
    except Exception:  # noqa: BLE001
        logger.debug("distribution_update emit failed", exc_info=True)


def _project_scope(request: "web.Request", payload: dict[str, Any] | None = None) -> str | None:
    """The caller's project, from the body (mutations) or the query (reads).

    Optional so older/CLI-shaped callers keep working; when present it is
    enforced — a row from another project answers 404, never someone else's data.
    """
    value = (payload or {}).get("project") or (payload or {}).get("project_id") \
        or request.query.get("project")
    return str(value) if value else None


def _store():
    from .store import get_store

    return get_store()


def _svc():
    from . import service

    return service


def _outreach():
    from . import telegram_outreach

    return telegram_outreach


def _handle_errors(fn):
    """Map domain errors onto the deck's code taxonomy, then let real bugs surface."""

    async def wrapped(request: "web.Request") -> "web.Response":
        try:
            return await fn(request)
        except KeyError as exc:
            return _err(str(exc).strip("'"), 404, code="not_found")
        except PermissionError as exc:
            return _err(str(exc), 403, code="not_permitted")
        except TelegramError as exc:
            # The transport is unavailable or refused the call: the gate already
            # passed, so this is upstream, not a validation problem in the request.
            return _err(str(exc), 502, code="telegram_failed")
        except ValueError as exc:
            return _err(str(exc), 422, code="validation_failed")
        except Exception as exc:  # noqa: BLE001 — log, then report honestly
            logger.exception("distribution route failed: %s", fn.__name__)
            return _err(str(exc) or "internal error", 500, code="internal_error")

    wrapped.__name__ = getattr(fn, "__name__", "handler")
    return wrapped


# ── overview & policy ───────────────────────────────────────────────────────

@_handle_errors
async def handle_overview(request: "web.Request") -> "web.Response":
    return _ok(_svc().overview(_store()))


@_handle_errors
async def handle_policy(request: "web.Request") -> "web.Response":
    return _ok(_svc().policy_summary(_store()))


# ── projects ────────────────────────────────────────────────────────────────

@_handle_errors
async def handle_projects(request: "web.Request") -> "web.Response":
    store = _store()
    _svc().ensure_seeded(store)
    return _ok({"projects": store.list_projects()})


@_handle_errors
async def handle_project_create(request: "web.Request") -> "web.Response":
    project = _svc().create_project(await _body(request), _store())
    return _ok({"project": project}, status=201)


@_handle_errors
async def handle_project_get(request: "web.Request") -> "web.Response":
    store = _store()
    project = store.get_project(request.match_info["id"])
    if not project:
        raise KeyError(f"project not found: {request.match_info['id']}")
    campaigns = store.list_campaigns(project["id"])
    identities = store.list_identities(project["id"])
    pcs = store.list_project_channels(project["id"])
    return _ok({
        "project": project,
        "readiness": _svc().project_readiness(project),
        "campaigns": campaigns,
        "identities": identities,
        "channels": {
            "total": len(pcs),
            "eligible": len([p for p in pcs if p["eligibility"] == "eligible"]),
            "conditional": len([p for p in pcs if p["eligibility"] == "conditional"]),
            "ineligible": len([p for p in pcs if p["eligibility"] == "ineligible"]),
        },
    })


@_handle_errors
async def handle_project_update(request: "web.Request") -> "web.Response":
    project = _svc().update_project(request.match_info["id"], await _body(request), _store())
    return _ok({"project": project})


@_handle_errors
async def handle_project_recompute(request: "web.Request") -> "web.Response":
    count = _svc().recompute_project(request.match_info["id"], _store())
    return _ok({"recomputed": count})


@_handle_errors
async def handle_plan(request: "web.Request") -> "web.Response":
    limit = _clamp(request.query.get("limit"), 20, 1, 200)
    eligibility_filter = request.query.get("eligibility") or None
    return _ok(_svc().plan(request.match_info["id"], limit=limit,
                           eligibility_filter=eligibility_filter, store=_store()))


# ── channels ────────────────────────────────────────────────────────────────

@_handle_errors
async def handle_channels(request: "web.Request") -> "web.Response":
    rows = _svc().list_channels(
        project_id=request.query.get("project") or None,
        query=request.query.get("q") or None,
        status=request.query.get("status") or None,
        category=request.query.get("category") or None,
        language=request.query.get("language") or None,
        eligibility_filter=request.query.get("eligibility") or None,
        mode=request.query.get("mode") or None,
        limit=_clamp(request.query.get("limit"), 200, 1, 1000),
        store=_store(),
    )
    return _ok({"channels": rows, "count": len(rows)})


@_handle_errors
async def handle_channel_get(request: "web.Request") -> "web.Response":
    channel = _svc().get_channel(request.match_info["id"],
                                 request.query.get("project") or None, _store())
    if not channel:
        raise KeyError(f"channel not found: {request.match_info['id']}")
    return _ok({"channel": channel})


@_handle_errors
async def handle_channel_mode(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    row = _svc().set_channel_mode(
        request.match_info["id"], request.match_info["channel_id"],
        mode=payload.get("mode"),
        priority=payload.get("priority"),
        eligibility_value=payload.get("eligibility"),
        store=_store(),
    )
    return _ok({"project_channel": row})


# ── campaigns ───────────────────────────────────────────────────────────────

@_handle_errors
async def handle_campaigns(request: "web.Request") -> "web.Response":
    return _ok({"campaigns": _store().list_campaigns(request.query.get("project") or None)})


@_handle_errors
async def handle_campaign_create(request: "web.Request") -> "web.Response":
    campaign = _svc().create_campaign(await _body(request), _store())
    await _notify(request, "campaign_create", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok(campaign, status=201)


@_handle_errors
async def handle_campaign_get(request: "web.Request") -> "web.Response":
    return _ok(_svc().campaign_detail(request.match_info["id"], _store()))


@_handle_errors
async def handle_campaign_update(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    result = _svc().update_campaign(request.match_info["id"], payload, store=_store(),
                                    project_id=_project_scope(request, payload))
    await _notify(request, "campaign_update", {"id": request.match_info["id"],
                                               "project": _project_scope(request, payload) or ""})
    return _ok(result)


@_handle_errors
async def handle_campaign_delete(request: "web.Request") -> "web.Response":
    result = _svc().delete_campaign(request.match_info["id"], store=_store(),
                                    project_id=_project_scope(request))
    await _notify(request, "campaign_delete", {"id": request.match_info["id"],
                                               "project": _project_scope(request) or ""})
    return _ok(result)


# ── content ─────────────────────────────────────────────────────────────────

@_handle_errors
async def handle_contents(request: "web.Request") -> "web.Response":
    return _ok({"contents": _store().list_contents(
        request.query.get("project") or None, request.query.get("status") or None)})


@_handle_errors
async def handle_content_create(request: "web.Request") -> "web.Response":
    content = _svc().create_content(await _body(request), _store())
    await _notify(request, "content_create", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok({"content": content}, status=201)


@_handle_errors
async def handle_content_get(request: "web.Request") -> "web.Response":
    content = _store().get_content(request.match_info["id"])
    if not content:
        raise KeyError(f"content not found: {request.match_info['id']}")
    _svc()._require_project_scope(content, _project_scope(request), what="content")
    content["versions"] = _store().list_versions(content["id"])
    return _ok({"content": content})


@_handle_errors
async def handle_content_update(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    content = _svc().update_document(request.match_info["id"], payload, store=_store(),
                                     project_id=_project_scope(request, payload))
    await _notify(request, "content_edit", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok({"content": content})


@_handle_errors
async def handle_block_update(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    content = _svc().update_block(
        request.match_info["id"], request.match_info["block_id"],
        text=payload.get("text"), meta=payload.get("meta"),
        author=str(payload.get("author") or "human"), store=_store(),
        project_id=_project_scope(request, payload))
    await _notify(request, "content_edit", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok({"content": content})


@_handle_errors
async def handle_regenerate(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    block_id = payload.get("block_id")
    if not block_id:
        raise ValueError("block_id is required")
    content = _svc().regenerate_block(
        request.match_info["id"], str(block_id),
        action=str(payload.get("action") or "rewrite"),
        instruction=str(payload.get("instruction") or ""),
        identity_id=payload.get("identity_id"),
        store=_store(),
        project_id=_project_scope(request, payload))
    await _notify(request, "content_regenerate", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok({"content": content, "alternatives": content.get("alternatives") or []})


@_handle_errors
async def handle_versions(request: "web.Request") -> "web.Response":
    content = _store().get_content(request.match_info["id"])
    if not content:
        raise KeyError(f"content not found: {request.match_info['id']}")
    _svc()._require_project_scope(content, _project_scope(request), what="content")
    return _ok({"versions": _store().list_versions(request.match_info["id"])})


@_handle_errors
async def handle_restore(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    version = int(payload.get("version") or 0)
    if version <= 0:
        raise ValueError("version is required")
    await _notify(request, "content_restore", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok({"content": _svc().restore_version(
        request.match_info["id"], version, store=_store(),
        project_id=_project_scope(request, payload))})


@_handle_errors
async def handle_translate(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    locale = str(payload.get("locale") or "").strip()
    if not locale:
        raise ValueError("locale is required")
    await _notify(request, "content_translate", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok({"content": _svc().translate_content(
        request.match_info["id"], locale, identity_id=payload.get("identity_id"),
        store=_store(), project_id=_project_scope(request, payload))}, status=201)


@_handle_errors
async def handle_review(request: "web.Request") -> "web.Response":
    return _ok(_svc().review_content(request.match_info["id"], _store(),
                                     project_id=_project_scope(request)))


# ── identities ──────────────────────────────────────────────────────────────

@_handle_errors
async def handle_identities(request: "web.Request") -> "web.Response":
    store = _store()
    return _ok({
        "identities": store.list_identities(request.query.get("project") or None),
        "unavailable": store.get_setting("schema_unavailable_identities") or [],
    })


@_handle_errors
async def handle_identity_create(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    if not payload.get("id") or not payload.get("label"):
        raise ValueError("an identity needs an id and a label")
    store = _store()
    store.save_identity({
        "id": payload["id"], "project_id": payload.get("project_id"),
        "label": payload["label"], "kind": payload.get("kind") or "world",
        "platforms": payload.get("platforms") or [], "languages": payload.get("languages") or ["en"],
        "voice": payload.get("voice") or {}, "restrictions": payload.get("restrictions") or [],
        "disclosure": payload.get("disclosure"), "note": payload.get("note"),
        "authorized": 1 if payload.get("authorized", True) else 0,
        "account_ref": payload.get("account_ref"),
    })
    return _ok({"identity": store.get_identity(payload["id"])}, status=201)


# ── publications ────────────────────────────────────────────────────────────

@_handle_errors
async def handle_publications(request: "web.Request") -> "web.Response":
    return _ok({"publications": _store().list_publications(
        request.query.get("project") or None, request.query.get("status") or None)})


@_handle_errors
async def handle_publication_prepare(request: "web.Request") -> "web.Response":
    result = _svc().prepare_publication(await _body(request), _store())
    await _notify(request, "publication_prepare", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok(result, status=201 if result.get("created") else 200)


@_handle_errors
async def handle_publication_get(request: "web.Request") -> "web.Response":
    store = _store()
    pub = store.get_publication(request.match_info["id"])
    if not pub:
        raise KeyError(f"publication not found: {request.match_info['id']}")
    _svc()._require_project_scope(pub, _project_scope(request), what="publication")
    return _ok({
        "publication": pub,
        "attempts": store.list_attempts(pub["id"]),
        "approval": store.latest_approval(pub["id"]),
    })


@_handle_errors
async def handle_publication_approve(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    await _notify(request, "approve", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok(_svc().approve_publication(
        request.match_info["id"], by=str(payload.get("by") or "operator"),
        note=payload.get("note"), final_url=payload.get("final_url"), store=_store(),
        project_id=_project_scope(request, payload)))


@_handle_errors
async def handle_publication_reject(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    await _notify(request, "reject", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok(_svc().reject_publication(
        request.match_info["id"], by=str(payload.get("by") or "operator"),
        reason=str(payload.get("reason") or ""), store=_store(),
        project_id=_project_scope(request, payload)))


@_handle_errors
async def handle_publication_publish(request: "web.Request") -> "web.Response":
    from .social_bridge import publish_to_social

    payload = await _body(request)
    operator = None
    if payload.get("profile"):
        from .cdp_operator import CdpFormOperator, OperatorError

        try:
            operator = CdpFormOperator.for_profile(str(payload["profile"]),
                                                   evidence_dir=_svc()._evidence_dir())
        except OperatorError as exc:
            raise ValueError(str(exc)) from exc
    result = _svc().publish(request.match_info["id"], store=_store(),
                            social_publish=publish_to_social,
                            retry=bool(payload.get("retry")),
                            form_operator=operator,
                            project_id=_project_scope(request, payload))
    await _notify(request, "publish", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok(result, status=200 if result.get("ok") else 409)


@_handle_errors
async def handle_publication_record(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    url = str(payload.get("url") or "").strip()
    if not url:
        raise ValueError("url is required")
    await _notify(request, "record", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok(_svc().mark_published(request.match_info["id"], url=url,
                                     note=payload.get("note"), store=_store(),
                                     project_id=_project_scope(request, payload)))


@_handle_errors
async def handle_publication_verify(request: "web.Request") -> "web.Response":
    await _notify(request, "verify", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok(_svc().verify_publication(request.match_info["id"], _store(),
                                         project_id=_project_scope(request)))


@_handle_errors
async def handle_publications_due(request: "web.Request") -> "web.Response":
    from .social_bridge import publish_to_social

    payload = await _body(request)
    result = _svc().publish_due(store=_store(), dry_run=bool(payload.get("dry_run")),
                                social_publish=publish_to_social)
    if result["due"] and not result["dry_run"]:
        await _notify(request, "publish_due", {"due": result["due"]})
    return _ok(result)


@_handle_errors
async def handle_publication_revoke(request: "web.Request") -> "web.Response":
    payload = await _body(request)
    await _notify(request, "revoke", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok(_svc().revoke_publication(
        request.match_info["id"], by=str(payload.get("by") or "operator"),
        reason=str(payload.get("reason") or ""), store=_store(),
        project_id=_project_scope(request, payload)))


# ── analytics ───────────────────────────────────────────────────────────────

@_handle_errors
async def handle_analytics(request: "web.Request") -> "web.Response":
    project_id = request.query.get("project") or ""
    if not project_id:
        raise ValueError("project is required")
    return _ok(_svc().analytics(project_id, _store()))


@_handle_errors
async def handle_event(request: "web.Request") -> "web.Response":
    return _ok(_svc().record_event(await _body(request), _store()), status=201)


# ── maintenance ─────────────────────────────────────────────────────────────

@_handle_errors
async def handle_maintain(request: "web.Request") -> "web.Response":
    store = _store()
    payload = await _body(request)
    await _notify(request, "maintain", {"id": request.match_info.get("id", ""), "project": _project_scope(request) or ""})
    return _ok(_svc().maintenance(store, recompute=bool(payload.get("recompute", True))))


# ── telegram outreach ──────────────────────────────────────────────────────

@_handle_errors
async def handle_telegram_accounts(request: "web.Request") -> "web.Response":
    outreach = _outreach()
    cfg = outreach.load_config()
    return _ok({
        "accounts": [_public_account(row) for row in outreach.list_accounts(config=cfg)],
        "quota": outreach.quota_today(config=cfg),
    })


@_handle_errors
async def handle_telegram_account_save(request: "web.Request") -> "web.Response":
    """Add/update an account, or enable/disable one by name.

    Re-adding a name updates it; omitted fields keep the stored values, so the
    UI's enable toggle cannot silently reset a limit.
    """
    outreach = _outreach()
    payload = await _body(request)
    cfg = outreach.load_config()
    name = str(payload.get("name") or "").strip()
    toggled = False
    toggled_account = None
    for key, enabled in (("enable", True), ("disable", False)):
        target_name = str(payload.get(key) or "").strip()
        if target_name:
            toggled_account = outreach.set_account_enabled(target_name, enabled, config=cfg)
            toggled = True

    account = toggled_account if not name else None
    created = False
    if name:
        existing = outreach.find_account(cfg, name) or {}
        created = not existing
        spacing_min = payload.get("spacing_min", payload.get("spacing_min_minutes"))
        spacing_max = payload.get("spacing_max", payload.get("spacing_max_minutes"))
        account = outreach.add_account(
            name,
            session_path=str(payload.get("session_path") or existing.get("session_path") or ""),
            api_id=payload.get("api_id") if payload.get("api_id") is not None
            else existing.get("api_id"),
            api_hash=payload.get("api_hash") or existing.get("api_hash"),
            daily_limit=_int_or(payload.get("daily_limit"),
                                int(existing.get("daily_limit") or outreach.DEFAULT_DAILY_LIMIT)),
            spacing_min_minutes=_int_or(
                spacing_min, int(existing.get("spacing_min_minutes") or outreach.DEFAULT_SPACING_MIN)),
            spacing_max_minutes=_int_or(
                spacing_max, int(existing.get("spacing_max_minutes") or outreach.DEFAULT_SPACING_MAX)),
            warmup=bool(payload.get("warmup", existing.get("warmup", True))),
            enabled=bool(payload.get("enabled", existing.get("enabled", True))),
            config=cfg,
        )
    if not name and not toggled:
        raise ValueError("an account name (or enable/disable) is required")
    return _ok({
        "account": _public_account(account) if account else None,
        "accounts": [_public_account(row) for row in outreach.list_accounts(config=cfg)],
        "quota": outreach.quota_today(config=cfg),
    }, status=201 if created else 200)


@_handle_errors
async def handle_telegram_targets(request: "web.Request") -> "web.Response":
    outreach = _outreach()
    return _ok({"targets": outreach.list_targets(
        project_id=request.query.get("project") or None)})


@_handle_errors
async def handle_telegram_target_save(request: "web.Request") -> "web.Response":
    """Register/update a destination, or toggle an existing one by target id."""
    outreach = _outreach()
    payload = await _body(request)
    raw_target = str(payload.get("target") or "").strip()
    if not raw_target:
        raise ValueError("a target is required")
    project_id = str(payload.get("project") or payload.get("project_id") or "").strip()
    cfg = outreach.load_config()

    if not project_id:
        # No project means no add: resolve the row and treat the call as a toggle.
        existing = outreach.find_target(cfg, raw_target)
        if existing is None:
            raise ValueError("a target needs a project id")
        enabled = bool(payload.get("enabled", not bool(payload.get("disable"))))
        row = outreach.set_target_enabled(existing["id"], enabled, config=cfg)
        return _ok({"target": row, "targets": outreach.list_targets(config=cfg)})

    daily_limit = payload.get("daily_limit")
    row = outreach.add_target(
        project_id,
        raw_target,
        kind=str(payload.get("kind") or "telegram_group"),
        title=str(payload.get("title") or ""),
        language=str(payload.get("language") or "ru"),
        rules_note=str(payload.get("rules", payload.get("rules_note")) or ""),
        daily_limit=None if daily_limit in (None, "") else int(daily_limit),
        cooldown_days=_int_or(payload.get("cooldown_days"), outreach.DEFAULT_COOLDOWN_DAYS),
        enabled=bool(payload.get("enabled", not bool(payload.get("disable")))),
        config=cfg,
    )
    return _ok({"target": row, "targets": outreach.list_targets(config=cfg)})


@_handle_errors
async def handle_telegram_drafts(request: "web.Request") -> "web.Response":
    outreach = _outreach()
    cfg = outreach.load_config()
    drafts = outreach.list_drafts(
        cfg,
        project_id=request.query.get("project") or None,
        state=request.query.get("state") or None,
    )
    # A screen sends text_version back with Approve, so an edit in between is caught.
    return _ok({"drafts": [
        {**draft, "text_version": outreach.text_version(draft, cfg)} for draft in drafts
    ]})


@_handle_errors
async def handle_telegram_draft_create(request: "web.Request") -> "web.Response":
    """Queue one message for one target. Nothing is sent and nothing is approved."""
    outreach = _outreach()
    payload = await _body(request)
    raw_target = str(payload.get("target") or "").strip()
    if not raw_target:
        raise ValueError("a draft needs a target")
    cfg = outreach.load_config()
    target = outreach.find_target(cfg, raw_target)
    if target is None:
        raise KeyError(f"no target matches '{raw_target}'")
    variants = payload.get("variants")
    if variants is not None and not isinstance(variants, list):
        raise ValueError("variants must be a list of strings")
    project_id = str(payload.get("project") or target.get("project_id") or "")
    variant_key = str(payload.get("variant_key") or f"{project_id}|{target['id']}")
    body = str(payload.get("body") or "")
    if variants:
        # Same stable choice the CLI makes; the gate never sees a random body.
        body = outreach.select_variant([str(item) for item in variants], variant_key)
    draft = outreach.create_draft(
        project_id, target["id"], body,
        variant_key=variant_key if variants else "",
        config=cfg,
    )
    return _ok({"draft": draft, "target": dict(target)}, status=201)


@_handle_errors
async def handle_telegram_review(request: "web.Request") -> "web.Response":
    """Send the draft(s) as review cards: Open / Approve / Reject / Back / Close in Telegram."""
    from . import telegram_cards

    outreach = _outreach()
    payload = await _body(request)
    cfg = outreach.load_config()
    draft_id = str(payload.get("draft_id") or "").strip()
    if draft_id and outreach.find_draft(cfg, draft_id) is None:
        raise KeyError(f"no draft matches '{draft_id}'")
    receipts = await asyncio.to_thread(
        telegram_cards.send_review_cards,
        draft=draft_id,
        chat=payload.get("chat") or None,
        account=str(payload.get("account") or "").strip() or None,
        limit=_int_or(payload.get("limit"), 0),
        dry_run=bool(payload.get("dry_run")),
    )
    return _ok({"receipts": receipts, "count": len(receipts)})


@_handle_errors
async def handle_telegram_approve(request: "web.Request") -> "web.Response":
    outreach = _outreach()
    payload = await _body(request)
    draft_id = str(payload.get("draft_id") or "").strip()
    if not draft_id:
        raise ValueError("draft_id is required")
    cfg = outreach.load_config()
    draft = outreach.find_draft(cfg, draft_id)
    if draft is None:
        raise KeyError(f"no draft matches '{draft_id}'")
    # Optional: the text_version of the words the approver was shown.
    shown = str(payload.get("text_version") or "")
    if shown:
        current = outreach.text_version(draft, cfg)
        if current and shown != current:
            return _err(
                "not approved: the draft changed after it was shown; "
                "read the current words and approve again",
                409,
                code="stale_draft",
            )
    row = outreach.approve(draft_id, note=str(payload.get("note") or ""), config=cfg)
    return _ok({"draft": row})


@_handle_errors
async def handle_telegram_reject(request: "web.Request") -> "web.Response":
    outreach = _outreach()
    payload = await _body(request)
    draft_id = str(payload.get("draft_id") or "").strip()
    if not draft_id:
        raise ValueError("draft_id is required")
    cfg = outreach.load_config()
    if outreach.find_draft(cfg, draft_id) is None:
        raise KeyError(f"no draft matches '{draft_id}'")
    row = outreach.reject(draft_id, note=str(payload.get("note") or ""), config=cfg)
    return _ok({"draft": row})


@_handle_errors
async def handle_telegram_post(request: "web.Request") -> "web.Response":
    """Gate → send → journal. A blocked draft answers 409 with the gate report."""
    outreach = _outreach()
    payload = await _body(request)
    draft_id = str(payload.get("draft_id") or "").strip()
    if not draft_id:
        raise ValueError("draft_id is required")
    cfg = outreach.load_config()
    if outreach.find_draft(cfg, draft_id) is None:
        raise KeyError(f"no draft matches '{draft_id}'")
    result = await asyncio.to_thread(
        outreach.post_approved, draft_id,
        account=str(payload.get("account") or "").strip() or None,
        url=str(payload.get("url") or ""),
        dry_run=bool(payload.get("dry_run")),
        config=cfg,
    )
    if result.get("ok"):
        return _ok(result)
    report = result.get("gate") or {}
    if result.get("blocked"):
        # The UI must never bypass approval: the blockers travel with the answer.
        return _err(result.get("error") or "the gate blocked this post", 409,
                    code="gate_blocked",
                    details={"gate": report, "draft": result.get("draft")})
    if result.get("post"):
        return _err(result.get("error") or "the transport failed", 502,
                    code="telegram_failed",
                    details={"gate": report, "post": result.get("post")})
    return _err(result.get("error") or "not posted", 422, code="validation_failed",
                details={"gate": report or None})


@_handle_errors
async def handle_telegram_verify(request: "web.Request") -> "web.Response":
    outreach = _outreach()
    payload = await _body(request)
    draft_id = str(payload.get("draft_id") or "").strip() or None
    result = await asyncio.to_thread(outreach.verify_posts, draft_id=draft_id)
    return _ok(result)


@_handle_errors
async def handle_telegram_status(request: "web.Request") -> "web.Response":
    return _ok(_outreach().status())


def _days_since(iso: str | None) -> int | None:
    from .gates import days_since

    return days_since(iso)


def _clamp(raw: Any, default: int, low: int, high: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _int_or(value: Any, fallback: int) -> int:
    if value is None or value == "":
        return fallback
    return int(value)


def _public_account(row: dict[str, Any]) -> dict[str, Any]:
    """The renderer never needs the api_hash: keep the secret in the config/vault."""
    public = dict(row)
    public["has_api_hash"] = bool(public.get("api_hash"))
    public["api_hash"] = None
    return public


# ── registration ────────────────────────────────────────────────────────────

def register(app: "web.Application") -> None:
    """Mount every route, gated on the ``distribution`` module being enabled."""
    from navig.modules.gate import requires_module

    g = requires_module("distribution")
    routes: list[tuple[str, str, Any]] = [
        ("GET", "/overview", handle_overview),
        ("GET", "/policy", handle_policy),
        ("GET", "/projects", handle_projects),
        ("POST", "/projects", handle_project_create),
        ("GET", "/projects/{id}", handle_project_get),
        ("PATCH", "/projects/{id}", handle_project_update),
        ("POST", "/projects/{id}/recompute", handle_project_recompute),
        ("GET", "/projects/{id}/plan", handle_plan),
        ("GET", "/channels", handle_channels),
        ("GET", "/channels/{id}", handle_channel_get),
        ("PUT", "/projects/{id}/channels/{channel_id}", handle_channel_mode),
        ("GET", "/campaigns", handle_campaigns),
        ("POST", "/campaigns", handle_campaign_create),
        ("GET", "/campaigns/{id}", handle_campaign_get),
        ("PATCH", "/campaigns/{id}", handle_campaign_update),
        ("DELETE", "/campaigns/{id}", handle_campaign_delete),
        ("GET", "/contents", handle_contents),
        ("POST", "/contents", handle_content_create),
        ("GET", "/contents/{id}", handle_content_get),
        ("PATCH", "/contents/{id}", handle_content_update),
        ("POST", "/contents/{id}/blocks/{block_id}", handle_block_update),
        ("POST", "/contents/{id}/regenerate", handle_regenerate),
        ("GET", "/contents/{id}/versions", handle_versions),
        ("POST", "/contents/{id}/restore", handle_restore),
        ("POST", "/contents/{id}/translate", handle_translate),
        ("GET", "/contents/{id}/review", handle_review),
        ("GET", "/identities", handle_identities),
        ("POST", "/identities", handle_identity_create),
        ("GET", "/publications", handle_publications),
        ("POST", "/publications", handle_publication_prepare),
        ("GET", "/publications/{id}", handle_publication_get),
        ("POST", "/publications/{id}/approve", handle_publication_approve),
        ("POST", "/publications/{id}/reject", handle_publication_reject),
        ("POST", "/publications/{id}/publish", handle_publication_publish),
        ("POST", "/publications/{id}/record", handle_publication_record),
        ("POST", "/publications/{id}/verify", handle_publication_verify),
        ("POST", "/publications/{id}/revoke", handle_publication_revoke),
        ("POST", "/publications/due", handle_publications_due),
        ("GET", "/analytics", handle_analytics),
        ("POST", "/events", handle_event),
        ("POST", "/maintain", handle_maintain),
        ("GET", "/telegram/accounts", handle_telegram_accounts),
        ("POST", "/telegram/accounts", handle_telegram_account_save),
        ("GET", "/telegram/targets", handle_telegram_targets),
        ("POST", "/telegram/targets", handle_telegram_target_save),
        ("GET", "/telegram/drafts", handle_telegram_drafts),
        ("POST", "/telegram/drafts", handle_telegram_draft_create),
        ("POST", "/telegram/review", handle_telegram_review),
        ("POST", "/telegram/approve", handle_telegram_approve),
        ("POST", "/telegram/reject", handle_telegram_reject),
        ("POST", "/telegram/post", handle_telegram_post),
        ("POST", "/telegram/verify", handle_telegram_verify),
        ("GET", "/telegram/status", handle_telegram_status),
    ]
    for method, suffix, handler in routes:
        path = f"{BASE}{suffix}"
        wrapped = g(handler)
        if method == "GET":
            app.router.add_get(path, wrapped)
        elif method == "POST":
            app.router.add_post(path, wrapped)
        elif method == "PATCH":
            app.router.add_patch(path, wrapped)
        elif method == "PUT":
            app.router.add_put(path, wrapped)
        elif method == "DELETE":
            app.router.add_delete(path, wrapped)
    logger.debug("navig-distribution: %d routes mounted", len(routes))


def routes_snapshot() -> list[dict[str, str]]:
    """The route table as data — used by the CLI and by a test that pins it."""
    return [{"method": m, "path": f"{BASE}{s}"} for m, s, _ in (
        ("GET", "/overview", None), ("GET", "/policy", None), ("GET", "/projects", None),
        ("POST", "/projects", None), ("GET", "/projects/{id}", None),
        ("PATCH", "/projects/{id}", None), ("POST", "/projects/{id}/recompute", None),
        ("GET", "/projects/{id}/plan", None), ("GET", "/channels", None),
        ("GET", "/channels/{id}", None), ("PUT", "/projects/{id}/channels/{channel_id}", None),
        ("GET", "/campaigns", None), ("POST", "/campaigns", None), ("GET", "/campaigns/{id}", None),
        ("PATCH", "/campaigns/{id}", None), ("DELETE", "/campaigns/{id}", None),
        ("GET", "/contents", None), ("POST", "/contents", None), ("GET", "/contents/{id}", None),
        ("PATCH", "/contents/{id}", None), ("POST", "/contents/{id}/blocks/{block_id}", None),
        ("POST", "/contents/{id}/regenerate", None), ("GET", "/contents/{id}/versions", None),
        ("POST", "/contents/{id}/restore", None), ("POST", "/contents/{id}/translate", None),
        ("GET", "/contents/{id}/review", None), ("GET", "/identities", None),
        ("POST", "/identities", None), ("GET", "/publications", None),
        ("POST", "/publications", None), ("GET", "/publications/{id}", None),
        ("POST", "/publications/{id}/approve", None), ("POST", "/publications/{id}/reject", None),
        ("POST", "/publications/{id}/publish", None), ("POST", "/publications/{id}/record", None),
        ("POST", "/publications/{id}/verify", None),
        ("POST", "/publications/{id}/revoke", None),
        ("POST", "/publications/due", None),
        ("GET", "/analytics", None),
        ("POST", "/events", None), ("POST", "/maintain", None),
        ("GET", "/telegram/accounts", None), ("POST", "/telegram/accounts", None),
        ("GET", "/telegram/targets", None), ("POST", "/telegram/targets", None),
        ("GET", "/telegram/drafts", None), ("POST", "/telegram/drafts", None),
        ("POST", "/telegram/review", None), ("POST", "/telegram/approve", None),
        ("POST", "/telegram/reject", None), ("POST", "/telegram/post", None),
        ("POST", "/telegram/verify", None), ("GET", "/telegram/status", None),
    )]


def dump_routes() -> str:
    return json.dumps(routes_snapshot(), indent=2)
