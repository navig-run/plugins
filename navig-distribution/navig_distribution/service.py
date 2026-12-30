"""Distribution service — the operations both the deck routes and the CLI call.

Every function here is project-scoped, side-effect-explicit and returns plain
dicts (JSON-ready). Nothing in this module knows about HTTP or Rich; the route
and CLI layers stay thin, and the tests can drive the whole product without a
server.

Two rules are enforced here rather than in the UI:

* **A publication exists once.** The idempotency key is derived from channel,
  destination, identity and content hash; preparing the same act twice returns
  the same row instead of creating a second one.
* **Nothing is marked published without a public URL.** The manual path records
  the operator's submission, verifies the URL, and only then moves the row to
  PUBLISHED.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from . import adapters, content as content_mod, eligibility, gates, lint, localize, policy, states
from . import urls
from .store import DistributionStore, get_store

#: Statuses whose content may still be edited.
EDITABLE = {"DRAFT", "READY", "PLANNED", "DRAFTED", "NEEDS_APPROVAL", "BLOCKED", "NEEDS_UPDATE"}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


#: A human approval lapses after this many days — the gate checks
#: ``expires_at``; before this fix nothing ever wrote it (dead branch).
APPROVAL_TTL_DAYS = 30


def _plus_days(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id(prefix: str) -> str:
    import uuid

    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# ── bootstrap ────────────────────────────────────────────────────────────────

def _gate_settings() -> dict[str, Any]:
    """The module settings the gate enforces (stale window, mode ceiling)."""
    from . import settings as module_settings

    current = module_settings.load()
    return {"stale_days": int(current["stale_days"]),
            "mode_ceiling": str(current["default_mode"])}


def ensure_seeded(store: DistributionStore | None = None) -> dict[str, Any]:
    """Import the bundled dataset on first use. Idempotent and cheap after that."""
    from . import seed

    store = store or get_store()
    if store.count_channels():
        return {"applied": False, "channels": store.count_channels()}
    return seed.import_all(store)


def overview(store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    ensure_seeded(store)
    projects = store.list_projects()
    pubs = store.list_publications()
    campaigns = store.list_campaigns()
    channels = store.count_channels()

    per_project: list[dict[str, Any]] = []
    for project in projects:
        scoped = [p for p in pubs if p.get("project_id") == project["id"]]
        pcs = store.list_project_channels(project["id"])
        per_project.append({
            "id": project["id"],
            "name": project["name"],
            "slug": project["slug"],
            "status": project["status"],
            "stage": project["stage"],
            "category": project["category"],
            "channels": len(pcs),
            "eligible": len([p for p in pcs if p["eligibility"] == "eligible"]),
            "conditional": len([p for p in pcs if p["eligibility"] == "conditional"]),
            "campaigns": len([c for c in campaigns if c["project_id"] == project["id"]]),
            "publications": len(scoped),
            "published": len([p for p in scoped if p["status"] == "PUBLISHED"]),
            "awaiting_approval": len([p for p in scoped if p["status"] == "NEEDS_APPROVAL"]),
            "needs_classification": project["status"] == "needs-classification",
            "readiness": project_readiness(project),
        })

    return {
        "projects": per_project,
        "totals": {
            "projects": len(projects),
            "channels": channels,
            "campaigns": len(campaigns),
            "publications": len(pubs),
            "published": len([p for p in pubs if p["status"] == "PUBLISHED"]),
            "awaiting_approval": len([p for p in pubs if p["status"] == "NEEDS_APPROVAL"]),
        },
        "policy": policy_summary(store),
        "recent": pubs[:8],
        "generated_at": _now(),
    }


def policy_summary(store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    pub_policy = store.get_setting("publication_policy") or policy.default_policy()
    return {
        "autoAllowlist": pub_policy.get("autoAllowlist") or [],
        "manualChannels": pub_policy.get("manualChannels") or [],
        "neverPublish": pub_policy.get("neverPublish") or [],
        "maxRiskForAuto": pub_policy.get("maxRiskForAuto") or "low",
        "notes": pub_policy.get("notes") or [],
        "auto_enabled": bool(pub_policy.get("autoAllowlist")),
    }


def project_readiness(project: dict[str, Any]) -> dict[str, Any]:
    """What still blocks this project from a first publication."""
    checks = [
        ("classified", project.get("category") not in (None, "", "unknown"),
         "product category is known"),
        ("claims", bool(project.get("claims")), "at least one verified product claim"),
        ("audiences", bool(project.get("audiences")), "at least one target audience"),
        ("website", bool(project.get("website")), "a public entry point"),
        ("channels", bool(project.get("allowed_channels")), "declared channel focus"),
        ("identity", True, "a publishing identity is configured"),
        ("voice", bool(project.get("voice")), "a voice guideline"),
    ]
    failed = [{"id": key, "detail": detail} for key, ok, detail in checks if not ok]
    return {"ready": not failed, "missing": failed, "score": len(checks) - len(failed)}


# ── projects ────────────────────────────────────────────────────────────────

def create_project(payload: dict[str, Any], store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    import re

    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("a project needs a name")
    slug = str(payload.get("slug") or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"))
    if not slug:
        raise ValueError("a project needs a slug")
    project = {
        "id": str(payload.get("id") or slug),
        "slug": slug,
        "name": name,
        "category": str(payload.get("category") or "unknown"),
        "secondary_categories": payload.get("secondary_categories") or [],
        "status": str(payload.get("status") or "draft"),
        "stage": str(payload.get("stage") or "unknown"),
        "website": payload.get("website"),
        "repos": payload.get("repos") or [],
        "languages": payload.get("languages") or ["en"],
        "audiences": payload.get("audiences") or [],
        "voice": payload.get("voice") or {},
        "canon": payload.get("canon") or {},
        "claims": payload.get("claims") or [],
        "assets": payload.get("assets") or [],
        "objectives": payload.get("objectives") or [],
        "attribution": payload.get("attribution") or {},
        "allowed_channels": payload.get("allowed_channels") or [],
        "forbidden_channels": payload.get("forbidden_channels") or [],
        "approval_policy": payload.get("approval_policy") or {},
        "competitors": payload.get("competitors") or [],
        "verified_at": payload.get("verified_at"),
    }
    store.save_project(project)
    recompute_project(project["id"], store)
    return store.get_project(project["id"]) or project


def update_project(project_id: str, payload: dict[str, Any],
                   store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    current = store.get_project(project_id)
    if not current:
        raise KeyError(f"project not found: {project_id}")
    editable = {"name", "slug", "category", "secondary_categories", "status", "stage", "website",
                "repos", "languages", "audiences", "voice", "canon", "claims", "assets",
                "objectives", "attribution", "allowed_channels", "forbidden_channels",
                "approval_policy", "competitors", "verified_at"}
    merged = {**current, **{k: v for k, v in payload.items() if k in editable}}
    store.save_project(merged)
    recompute_project(merged["id"], store)
    return store.get_project(merged["id"]) or merged


def recompute_project(project_id: str, store: DistributionStore | None = None) -> int:
    """Re-derive every eligibility row after a project profile changes."""
    store = store or get_store()
    project = store.get_project(project_id)
    if not project:
        return 0
    pub_policy = store.get_setting("publication_policy") or policy.default_policy()
    count = 0
    for channel in store.list_channels(limit=1000):
        evaluated = eligibility.evaluate(project, channel, publication_policy=pub_policy)
        store.save_project_channel(project_id, str(channel["id"]), {
            "eligibility": evaluated["eligibility"],
            "fit_score": evaluated["fit_score"],
            "fit_band": evaluated["fit_band"],
            "content_types": evaluated["content_types"],
            "mode": evaluated["mode"],
            "priority": evaluated["priority"],
            "automation": evaluated["automation"],
            "reasons": evaluated["reasons"],
            "exclusions": evaluated["exclusions"],
            "last_verified": channel.get("verified_at"),
            "verified_by": "recompute",
        })
        count += 1
    return count


# ── channels & eligibility ──────────────────────────────────────────────────

def list_channels(*, project_id: str | None = None, query: str | None = None,
                  status: str | None = None, category: str | None = None,
                  language: str | None = None, eligibility_filter: str | None = None,
                  mode: str | None = None, limit: int = 200,
                  store: DistributionStore | None = None) -> list[dict[str, Any]]:
    store = store or get_store()
    ensure_seeded(store)
    channels = store.list_channels(query=query, status=status, category=category,
                                  language=language, limit=limit)
    if not project_id:
        return [{**c, "eligibility": None} for c in channels]
    by_id = {pc["channel_id"]: pc for pc in store.list_project_channels(project_id)}
    out: list[dict[str, Any]] = []
    for channel in channels:
        pc = by_id.get(channel["id"])
        if not pc:
            continue
        if eligibility_filter and pc["eligibility"] != eligibility_filter:
            continue
        if mode and pc["mode"] != mode:
            continue
        out.append({**channel, "eligibility": pc})
    out.sort(key=lambda row: -(row["eligibility"]["fit_score"] if row["eligibility"] else 0))
    return out


def get_channel(channel_id: str, project_id: str | None = None,
                store: DistributionStore | None = None) -> dict[str, Any] | None:
    store = store or get_store()
    channel = store.get_channel(channel_id)
    if not channel:
        return None
    channel["sources"] = store.list_sources(channel_id)
    if project_id:
        channel["eligibility"] = store.get_project_channel(project_id, channel_id)
    return channel


def set_channel_mode(project_id: str, channel_id: str, *, mode: str | None = None,
                     priority: int | None = None, eligibility_value: str | None = None,
                     store: DistributionStore | None = None) -> dict[str, Any]:
    """Operator override. It can LOWER automation, never raise it."""
    store = store or get_store()
    pc = store.get_project_channel(project_id, channel_id)
    if not pc:
        raise KeyError("no eligibility row for this project and channel")
    channel = store.get_channel(channel_id) or {}
    pub_policy = store.get_setting("publication_policy") or policy.default_policy()
    floor, _ = policy.resolve_mode(channel, policy=pub_policy,
                                   project_ceiling=(store.get_project(project_id) or {})
                                   .get("approval_policy", {}).get("max_risk_for_auto"))
    if mode:
        if mode not in policy.MODES:
            raise ValueError(f"unknown mode: {mode}")
        if policy.MODES.index(mode) < policy.MODES.index(floor):
            raise PermissionError(
                f"cannot raise this channel to '{mode}': the destination's own rules cap it at '{floor}'")
    values: dict[str, Any] = {}
    if mode:
        values["mode"] = mode
    if priority is not None:
        values["priority"] = int(priority)
    if eligibility_value:
        if eligibility_value not in {"eligible", "conditional", "ineligible"}:
            raise ValueError("eligibility must be eligible, conditional or ineligible")
        values["eligibility"] = eligibility_value
    store.save_project_channel(project_id, channel_id, values or {})
    return store.get_project_channel(project_id, channel_id) or pc


def plan(project_id: str, *, limit: int = 20, eligibility_filter: str | None = None,
         store: DistributionStore | None = None) -> dict[str, Any]:
    """The "find the best N places to promote this" answer, with reasons."""
    store = store or get_store()
    project = store.get_project(project_id)
    if not project:
        raise KeyError(f"project not found: {project_id}")
    rows = store.list_project_channels(project_id)
    filtered = [r for r in rows
                if eligibility_filter is None or r["eligibility"] == eligibility_filter]
    filtered.sort(key=lambda r: (-r["fit_score"], r.get("channel_name") or ""))
    picked = filtered[:limit]
    channels = {r["channel_id"]: store.get_channel(r["channel_id"]) or {} for r in picked}
    return {
        "project": {"id": project["id"], "name": project["name"]},
        "generated_at": _now(),
        "count": len(picked),
        "readiness": project_readiness(project),
        "rows": [
            {
                **{k: r[k] for k in ("channel_id", "eligibility", "fit_score", "fit_band",
                                     "mode", "priority", "reasons", "exclusions", "content_types")},
                "channel": {
                    k: channels[r["channel_id"]].get(k) for k in
                    ("name", "url", "submit_url", "platform", "category", "language",
                     "risk", "status", "confidence", "verified_at", "content_format",
                     "automation_policy", "cost", "submission_type", "self_promo_policy")
                },
            }
            for r in picked
        ],
        "note": "Fit scores are a ranking heuristic over researched facts, not a measurement.",
    }


def recompute_scores(store: DistributionStore | None = None) -> int:
    store = store or get_store()
    return sum(recompute_project(p["id"], store) for p in store.list_projects())


# ── campaigns ───────────────────────────────────────────────────────────────

#: Campaign kinds. ``testing`` is a closed-testing wave: its "channels" are
#: people, and every message to one of them goes through the telegram gate.
CAMPAIGN_KINDS = ("general", "testing", "reply", "outreach")


def create_campaign(payload: dict[str, Any], store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    project_id = str(payload.get("project_id") or "")
    if not store.get_project(project_id):
        raise KeyError(f"project not found: {project_id}")
    kind = str(payload.get("kind") or "general").strip().lower()
    if kind not in CAMPAIGN_KINDS:
        raise ValueError(f"unknown campaign kind: {kind!r} (expected one of {', '.join(CAMPAIGN_KINDS)})")
    campaign = {
        "id": str(payload.get("id") or _new_id("cmp")),
        "project_id": project_id,
        "name": str(payload.get("name") or "Untitled campaign"),
        "kind": kind,
        "objective": str(payload.get("objective") or ""),
        "audience": str(payload.get("audience") or ""),
        "regions": payload.get("regions") or [],
        "languages": payload.get("languages") or [],
        "status": str(payload.get("status") or "proposed"),
        "thesis": payload.get("thesis"),
        "success_criteria": payload.get("success_criteria") or [],
        "budget_cents": int(payload.get("budget_cents") or 0),
        "starts_at": payload.get("starts_at"),
        "ends_at": payload.get("ends_at"),
    }
    store.save_campaign(campaign)
    channel_ids = payload.get("channel_ids")
    if channel_ids is not None:
        store.set_campaign_channels(campaign["id"], [str(c) for c in channel_ids])
    return campaign_detail(campaign["id"], store)


#: Campaign lifecycle states the UI offers; seeded rows also carry
#: ``proposal``/``original`` (research-era labels) and are kept as-is.
CAMPAIGN_STATUSES = ("proposed", "proposal", "original", "active", "paused", "completed", "archived")
_CAMPAIGN_FIELDS = ("name", "kind", "objective", "audience", "regions", "languages", "status", "thesis",
                    "success_criteria", "budget_cents", "starts_at", "ends_at")


def update_campaign(campaign_id: str, payload: dict[str, Any], *,
                    store: DistributionStore | None = None,
                    project_id: str | None = None) -> dict[str, Any]:
    """Edit a campaign's fields (and optionally its channels). Unknown keys are refused."""
    store = store or get_store()
    campaign = store.get_campaign(campaign_id)
    if not campaign:
        raise KeyError(f"campaign not found: {campaign_id}")
    _require_project_scope(campaign, project_id, what="campaign")
    unknown = sorted(set(payload) - set(_CAMPAIGN_FIELDS) - {"channel_ids", "project", "project_id"})
    if unknown:
        raise ValueError(f"campaign fields cannot be edited: {', '.join(unknown)}")
    if "project_id" in payload and str(payload["project_id"]) != campaign["project_id"]:
        raise ValueError("a campaign cannot move to another project")
    updated = dict(campaign)
    for key in _CAMPAIGN_FIELDS:
        if key in payload:
            updated[key] = payload[key]
    if str(updated.get("status")) not in CAMPAIGN_STATUSES:
        raise ValueError(f"status must be one of {', '.join(CAMPAIGN_STATUSES)}")
    updated["kind"] = str(updated.get("kind") or "general").strip().lower()
    if updated["kind"] not in CAMPAIGN_KINDS:
        raise ValueError(f"unknown campaign kind: {updated['kind']!r} "
                         f"(expected one of {', '.join(CAMPAIGN_KINDS)})")
    if not str(updated.get("name") or "").strip():
        raise ValueError("a campaign needs a name")
    try:
        updated["budget_cents"] = max(0, int(updated.get("budget_cents") or 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("budget_cents must be a whole number") from exc
    wanted = None
    if payload.get("channel_ids") is not None:
        # Checked before anything is written: a refused patch changes nothing.
        known = {c["id"] for c in store.list_channels(limit=10_000)}
        wanted = [str(c) for c in payload["channel_ids"]]
        missing = [c for c in wanted if c not in known]
        if missing:
            raise ValueError(f"unknown channel(s): {', '.join(missing[:5])}")
    store.save_campaign(updated)
    if wanted is not None:
        store.set_campaign_channels(campaign_id, wanted)
    return campaign_detail(campaign_id, store)


def delete_campaign(campaign_id: str, *, store: DistributionStore | None = None,
                    project_id: str | None = None) -> dict[str, Any]:
    """Remove a campaign — only when nothing references it; otherwise archive it.

    A campaign that documents or publications point at is history: deleting it
    would orphan attribution. Those are archived (status ``archived``), and the
    result says which happened.
    """
    store = store or get_store()
    campaign = store.get_campaign(campaign_id)
    if not campaign:
        raise KeyError(f"campaign not found: {campaign_id}")
    _require_project_scope(campaign, project_id, what="campaign")
    refs = store.campaign_references(campaign_id)
    if refs["contents"] or refs["publications"]:
        store.save_campaign({**campaign, "status": "archived"})
        return {"deleted": False, "archived": True, "references": refs,
                "campaign": store.get_campaign(campaign_id)}
    store.delete_campaign(campaign_id)
    return {"deleted": True, "archived": False, "references": refs, "campaign": None}


def campaign_detail(campaign_id: str, store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    campaign = store.get_campaign(campaign_id)
    if not campaign:
        raise KeyError(f"campaign not found: {campaign_id}")
    links = store.list_campaign_channels(campaign_id)
    project = store.get_project(campaign["project_id"]) or {}
    rows = []
    for link in links:
        pc = store.get_project_channel(campaign["project_id"], link["channel_id"]) or {}
        channel = store.get_channel(link["channel_id"]) or {}
        rows.append({
            "channel_id": link["channel_id"],
            "channel_name": link.get("channel_name"),
            "role": link.get("role"),
            "status": link.get("status"),
            "eligibility": pc.get("eligibility"),
            "fit_score": pc.get("fit_score"),
            "mode": pc.get("mode"),
            "submit_url": channel.get("submit_url") or channel.get("url"),
        })
    contents = [c for c in store.list_contents(campaign["project_id"]) if c.get("campaign_id") == campaign_id]
    return {
        "campaign": campaign,
        "project": {"id": project.get("id"), "name": project.get("name")},
        "channels": rows,
        "contents": contents,
    }


# ── content ─────────────────────────────────────────────────────────────────

def scaffold_blocks(project: dict[str, Any], channel: dict[str, Any],
                     kind: str = "article") -> list[dict[str, Any]]:
    """A deterministic first draft skeleton from the project's own facts.

    It is deliberately not prose: the operator (or an AI action on one block)
    fills each part, and every claim it offers is one the project recorded. That
    is how the app avoids inventing a launch post on its own.
    """
    claims = [c.get("claim") if isinstance(c, dict) else str(c) for c in project.get("claims") or []]
    first = claims[0] if claims else f"What {project.get('name')} is, in one sentence."
    blocks = [content_mod.make_block("headline", str(project.get("name") or ""))]
    blocks.append(content_mod.make_block("intro", first))
    blocks.append(content_mod.make_block("paragraph", "What it is:\n"))
    for claim in claims[1:4]:
        blocks.append(content_mod.make_block("list", claim))
    if project.get("website"):
        blocks.append(content_mod.make_block("cta", f"{project['website']}"))
    if channel.get("content_format"):
        blocks.append(content_mod.make_block("paragraph", f"Format this destination expects: {channel['content_format']}"))
    return blocks


def create_content(payload: dict[str, Any], store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    project_id = str(payload.get("project_id") or "")
    project = store.get_project(project_id)
    if not project:
        raise KeyError(f"project not found: {project_id}")
    channel = store.get_channel(str(payload.get("channel_id") or "")) or {}
    blocks = content_mod.normalise_blocks(payload.get("blocks") or []) or scaffold_blocks(project, channel)
    title = str(payload.get("title") or (blocks[0]["text"] if blocks else project["name"]))
    meta = dict(payload.get("meta") or {})
    if payload.get("campaign_id"):
        meta.setdefault("campaign", payload["campaign_id"])
    content = {
        "id": str(payload.get("id") or _new_id("cnt")),
        "project_id": project_id,
        "campaign_id": payload.get("campaign_id"),
        "channel_id": payload.get("channel_id"),
        "title": title,
        "kind": str(payload.get("kind") or "article"),
        "locale": str(payload.get("locale") or (project.get("languages") or ["en"])[0]),
        "status": str(payload.get("status") or "DRAFT"),
        "blocks": blocks,
        "meta": meta,
        "content_hash": content_mod.content_hash(title, blocks, meta),
        "version": 1,
    }
    store.save_content(content, author=str(payload.get("author") or "human"), reason="create")
    return store.get_content(content["id"]) or content


def _require_project_scope(row: dict[str, Any] | None, project_id: str | None,
                           *, what: str) -> dict[str, Any] | None:
    """Refuse a row from another project whenever the caller names its project.

    By-id reads are otherwise unscoped: a stale UI context (or any caller)
    could read or mutate another project's draft. KeyError maps to 404 at the
    route, so nothing about the other project leaks.
    """
    if row is None or not project_id:
        return row
    if str(row.get("project_id") or "") != str(project_id):
        raise KeyError(f"{what} not found in project {project_id}")
    return row


def update_block(content_id: str, block_id: str, *, text: str | None = None,
                 meta: dict[str, Any] | None = None, author: str = "human",
                 reason: str = "edit", store: DistributionStore | None = None,
                 project_id: str | None = None) -> dict[str, Any]:
    """Edit exactly one block, bump the version, keep the old one recoverable."""
    store = store or get_store()
    content = store.get_content(content_id)
    if not content:
        raise KeyError(f"content not found: {content_id}")
    _require_project_scope(content, project_id, what="content")
    if content["status"] not in EDITABLE:
        raise ValueError(f"content is {content['status']} and can no longer be edited")
    blocks = content_mod.normalise_blocks(content["blocks"])
    updated = content_mod.replace_block(blocks, block_id, text=text, meta=meta)
    return _save_revision(store, content, updated, author=author, reason=reason)


def update_document(content_id: str, payload: dict[str, Any], *, author: str = "human",
                    store: DistributionStore | None = None,
                    project_id: str | None = None) -> dict[str, Any]:
    store = store or get_store()
    content = store.get_content(content_id)
    if not content:
        raise KeyError(f"content not found: {content_id}")
    _require_project_scope(content, project_id, what="content")
    title = str(payload.get("title", content["title"]))
    meta = {**content.get("meta", {}), **(payload.get("meta") or {})}
    blocks = (content_mod.normalise_blocks(payload["blocks"]) if "blocks" in payload
              else content_mod.normalise_blocks(content["blocks"]))
    status = payload.get("status", content["status"])
    if status != content["status"] and content["status"] in EDITABLE:
        states.assert_transition(_publication_equivalent(content["status"]),
                                 _publication_equivalent(str(status)))
    return _save_revision(store, content, blocks, author=author, reason=str(payload.get("reason") or "edit"),
                          extra={"title": title, "meta": meta, "status": status})


def _publication_equivalent(status: str) -> str:
    """Content statuses map onto the publication machine for transition checks."""
    mapping = {"DRAFT": "DRAFTED", "READY": "NEEDS_APPROVAL", "APPROVED": "APPROVED"}
    return mapping.get(status, status if status in states.STATUSES else "DRAFTED")


def _save_revision(store: DistributionStore, content: dict[str, Any],
                   blocks: list[dict[str, Any]], *, author: str, reason: str,
                   extra: dict[str, Any] | None = None) -> dict[str, Any]:
    title = str((extra or {}).get("title", content["title"]))
    meta = (extra or {}).get("meta", content.get("meta") or {})
    new_hash = content_mod.content_hash(title, blocks, meta)
    changed = new_hash != content.get("content_hash")
    revision = {
        **content,
        "title": title,
        "meta": meta,
        "blocks": blocks,
        "content_hash": new_hash,
        "version": int(content.get("version") or 1) + (1 if changed else 0),
    }
    if extra and "status" in extra:
        revision["status"] = extra["status"]
    store.save_content(revision, author=author, reason=reason)
    return store.get_content(content["id"]) or revision


def regenerate_block(
    content_id: str,
    block_id: str,
    *,
    action: str = "rewrite",
    instruction: str = "",
    identity_id: str | None = None,
    generate: Callable[[list[dict[str, str]]], str] | None = None,
    store: DistributionStore | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Regenerate ONE block. The rest of the document is untouched by design."""
    store = store or get_store()
    content = store.get_content(content_id)
    if not content:
        raise KeyError(f"content not found: {content_id}")
    _require_project_scope(content, project_id, what="content")
    if content["status"] not in EDITABLE:
        raise ValueError(f"content is {content['status']} and can no longer be edited")
    blocks = content_mod.normalise_blocks(content["blocks"])
    _index, block = content_mod.find_block(blocks, block_id)
    if block["kind"] not in content_mod.TEXT_KINDS and block["kind"] != "list":
        raise ValueError(f"'{block['kind']}' blocks are not regenerated by the model")

    project = store.get_project(content["project_id"]) or {}
    identity = store.get_identity(identity_id) if identity_id else None
    channel = store.get_channel(str(content.get("channel_id") or "")) or {}
    messages = content_mod.build_edit_messages(
        action=action,
        text=str(block.get("text") or ""),
        instruction=instruction,
        project=project,
        identity=identity,
        destination=channel,
        locale=str(content.get("locale") or "en"),
    )
    output = (generate or _default_generate)(messages).strip()
    if not output:
        raise RuntimeError("the model returned nothing")
    alternatives = content_mod.split_alternatives(output) if action == "three-alternatives" else []
    text = alternatives[0] if alternatives else output
    updated = content_mod.replace_block(blocks, block_id, text=text)
    result = _save_revision(store, content, updated, author=f"ai:{action}",
                            reason=f"regenerate block {block_id} ({action})")
    result["alternatives"] = alternatives
    result["block_id"] = block_id
    return result


def _default_generate(messages: list[dict[str, str]]) -> str:
    """The only LLM entry point in this plugin (law: inference lives in navig.agent)."""
    from navig.llm.generate import llm_generate

    return llm_generate(messages, mode="big_tasks", temperature=0.7, timeout=120)


def restore_version(content_id: str, version: int, *,
                    store: DistributionStore | None = None,
                    project_id: str | None = None) -> dict[str, Any]:
    store = store or get_store()
    content = store.get_content(content_id)
    if not content:
        raise KeyError(f"content not found: {content_id}")
    _require_project_scope(content, project_id, what="content")
    old = store.get_version(content_id, version)
    if not old:
        raise KeyError(f"version {version} not found for {content_id}")
    restored = {
        **content,
        "blocks": content_mod.normalise_blocks(old["blocks"]),
        "meta": old.get("meta") or {},
        "content_hash": old.get("hash") or content.get("content_hash"),
        "version": int(content.get("version") or 1) + 1,
    }
    store.save_content(restored, author="human", reason=f"restore version {version}")
    return store.get_content(content_id) or restored


def translate_content(content_id: str, locale: str, *, identity_id: str | None = None,
                      generate: Callable[[list[dict[str, str]]], str] | None = None,
                      store: DistributionStore | None = None,
                      project_id: str | None = None) -> dict[str, Any]:
    """Create a NEW localised document; the source locale is never overwritten."""
    store = store or get_store()
    source = store.get_content(content_id)
    if not source:
        raise KeyError(f"content not found: {content_id}")
    _require_project_scope(source, project_id, what="content")
    project = store.get_project(source["project_id"]) or {}
    if locale not in (project.get("languages") or []):
        raise ValueError(f"{project.get('name')} does not publish in '{locale}'")
    translated: list[dict[str, Any]] = []
    for block in content_mod.normalise_blocks(source["blocks"]):
        if block["kind"] in content_mod.TEXT_KINDS:
            messages = content_mod.build_edit_messages(
                action="localize", text=block["text"], project=project,
                identity=store.get_identity(identity_id) if identity_id else None,
                locale=locale)
            text = (generate or _default_generate)(messages).strip() or block["text"]
            translated.append({**block, "text": text})
        else:
            translated.append(block)
    meta = {**(source.get("meta") or {}), "translated_from": source["id"],
            "translated_from_locale": source.get("locale")}
    title = next((b["text"] for b in translated if b["kind"] == "headline"), source["title"])
    doc = {
        **{k: source[k] for k in ("project_id", "campaign_id", "channel_id", "kind")},
        "id": _new_id("cnt"),
        "title": title,
        "locale": locale,
        "status": "DRAFT",
        "blocks": translated,
        "meta": meta,
        "content_hash": content_mod.content_hash(title, translated, meta),
        "version": 1,
    }
    store.save_content(doc, author="ai:localize", reason=f"localize {locale}")
    return store.get_content(doc["id"]) or doc


def review_content(content_id: str, store: DistributionStore | None = None,
                   project_id: str | None = None) -> dict[str, Any]:
    """Quality + canon + locale review, plus the limits that apply."""
    store = store or get_store()
    content = store.get_content(content_id)
    if not content:
        raise KeyError(f"content not found: {content_id}")
    _require_project_scope(content, project_id, what="content")
    project = store.get_project(content["project_id"]) or {}
    text = content_mod.plain_text(content_mod.normalise_blocks(content["blocks"]))
    quality = lint.lint_copy(text, project=project)
    glossary = localize.load_glossary()
    locale = localize.validate_locale(text, str(content.get("locale") or "en"), glossary)
    limits = [localize.check_limits("headline60", str(content.get("title") or ""))]
    return {
        "content_id": content_id,
        "quality": quality,
        "locale": locale,
        "limits": limits,
        "ok": quality["ok"] and locale["ok"] and all(limit["ok"] for limit in limits),
        "word_count": len(text.split()),
        "char_count": len(text),
    }


# ── publication ─────────────────────────────────────────────────────────────

def prepare_publication(payload: dict[str, Any],
                        store: DistributionStore | None = None) -> dict[str, Any]:
    """Create (or return) the publication for one channel + content + identity."""
    store = store or get_store()
    project_id = str(payload.get("project_id") or "")
    channel_id = str(payload.get("channel_id") or "")
    content_id = str(payload.get("content_id") or "")
    identity_id = str(payload.get("identity_id") or "")

    project = store.get_project(project_id)
    channel = store.get_channel(channel_id)
    content = store.get_content(content_id)
    identity = store.get_identity(identity_id)
    if not project or not channel or not content or not identity:
        missing = [name for name, value in
                   (("project", project), ("channel", channel),
                    ("content", content), ("identity", identity)) if not value]
        raise KeyError(f"missing: {', '.join(missing)}")
    pc = store.get_project_channel(project_id, channel_id)
    pub_policy = store.get_setting("publication_policy") or policy.default_policy()
    is_update = bool(payload.get("is_update"))

    canonical = str((content.get("meta") or {}).get("canonical_url")
                    or channel.get("submit_url") or channel.get("url") or "")
    # Channel→ref attribution: the posted destination always carries a joinable
    # ref (the channel slug) so a visit can be mapped back to its channel.
    if "ref=" not in canonical and channel_id and urls.is_ref_slug(channel_id):
        campaign_hint = str(payload.get("campaign_id") or content.get("campaign_id") or "")
        try:
            canonical = urls.build_tracked_url(
                canonical, ref=channel_id,
                campaign=campaign_hint if urls.is_ref_slug(campaign_hint) else "distribution",
                source="distribution")
        except urls.UrlError:
            pass  # keep the author's URL; the gate still warns about the missing ref
    key = gates.idempotency_key(project_id=project_id, channel_id=channel_id,
                                destination=canonical, identity_id=identity_id,
                                content_hash=str(content.get("content_hash") or ""))
    existing = store.find_publication_by_idem(key)
    if existing and str(existing.get("project_id") or "") == project_id:
        return {"publication": existing, "gate": None, "created": False}

    report = gates.evaluate(
        project=project, channel=channel, project_channel=pc, content=content,
        identity=identity, approval=None, pub_policy=pub_policy,
        publications=store.list_publications(project_id=project_id),
        existing_key=False, is_update=is_update,
        require_approval=False,
        **_gate_settings(),
    )
    status = "NEEDS_APPROVAL" if report.mode == policy.APPROVAL else "DRAFTED"
    if report.mode == policy.AUTO:
        status = "APPROVED"
    if not report.ok:
        status = "BLOCKED"

    publication = {
        "id": _new_id("pub"),
        "project_id": project_id,
        "campaign_id": payload.get("campaign_id") or content.get("campaign_id"),
        "channel_id": channel_id,
        "content_id": content_id,
        "content_version": content.get("version"),
        "content_hash": content.get("content_hash"),
        "identity_id": identity_id,
        "account_ref": identity.get("account_ref"),
        "destination": canonical,
        "mode": report.mode,
        "status": status,
        "is_update": 1 if is_update else 0,
        "url": None,
        "published_at": None,
        "scheduled_for": _scheduled_for(payload.get("scheduled_for")),
        "approval_id": None,
        "idempotency_key": key,
        "receipt": {"gate": gates.redact_report(report)},
        "metrics": {},
        "notes": payload.get("notes"),
    }
    store.save_publication(publication)
    attempt = store.add_attempt(publication["id"], "gate",
                               "passed" if report.ok else "blocked",
                               detail=json.dumps(gates.redact_report(report)["blockers"])[:2000])
    store.finish_attempt(attempt, "done")
    return {"publication": store.get_publication(publication["id"]), "gate": report.to_dict(),
            "created": True}


def approve_publication(publication_id: str, *, by: str = "operator",
                        note: str | None = None, final_url: str | None = None,
                        store: DistributionStore | None = None,
                        project_id: str | None = None) -> dict[str, Any]:
    """Bind a human approval to the exact content hash that will be submitted."""
    store = store or get_store()
    pub = store.get_publication(publication_id)
    if not pub:
        raise KeyError(f"publication not found: {publication_id}")
    _require_project_scope(pub, project_id, what="publication")
    content = store.get_content(str(pub.get("content_id") or "")) if pub.get("content_id") else None
    if not content:
        raise ValueError("the publication has no content document to approve")
    if content["content_hash"] != pub.get("content_hash"):
        raise ValueError("the content changed since this publication was prepared; prepare it again")
    assets = (content.get("meta") or {}).get("assets") or []
    approval = {
        "id": _new_id("apr"),
        "publication_id": publication_id,
        "project_id": pub["project_id"],
        "channel_id": pub["channel_id"],
        "identity_id": pub["identity_id"],
        "content_hash": pub["content_hash"],
        "assets_hash": content_mod.assets_hash(assets),
        "final_url": final_url or pub.get("destination"),
        "scheduled_for": pub.get("scheduled_for"),
        "status": "approved",
        "approved_by": by,
        "approved_at": _now(),
        # The gate's expiry branch was dead because nothing ever wrote this;
        # approvals now lapse after APPROVAL_TTL_DAYS unless re-approved.
        "expires_at": _plus_days(APPROVAL_TTL_DAYS),
        "note": note,
    }
    store.save_approval(approval)
    states.assert_transition(str(pub["status"]), "APPROVED")
    store.save_publication({**pub, "status": "APPROVED", "approval_id": approval["id"]})
    when = pub.get("scheduled_for")
    if when:
        # The approval binds the time: the row waits in SCHEDULED until
        # `publish due` (or a scheduled job running it) finds it due. An approval
        # that arrives after that time is due on the next run, not stranded.
        _advance(store, store.get_publication(publication_id) or pub, "SCHEDULED")
    attempt = store.add_attempt(publication_id, "approve", "approved",
                               detail=f"by {by} on content {str(pub['content_hash'])[:12]}…"
                                      + (f" · scheduled {when}" if when else ""))
    store.finish_attempt(attempt, "done")
    return {"publication": store.get_publication(publication_id), "approval": approval}


def reject_publication(publication_id: str, *, by: str = "operator", reason: str = "",
                       store: DistributionStore | None = None,
                       project_id: str | None = None) -> dict[str, Any]:
    store = store or get_store()
    pub = store.get_publication(publication_id)
    if not pub:
        raise KeyError(f"publication not found: {publication_id}")
    _require_project_scope(pub, project_id, what="publication")
    states.assert_transition(str(pub["status"]), "REJECTED")
    store.save_publication({**pub, "status": "REJECTED", "notes": reason or pub.get("notes")})
    attempt = store.add_attempt(publication_id, "review", "rejected", detail=f"by {by}: {reason}")
    store.finish_attempt(attempt, "done")
    return {"publication": store.get_publication(publication_id)}


def revoke_publication(publication_id: str, *, by: str = "operator", reason: str = "",
                       store: DistributionStore | None = None,
                       project_id: str | None = None) -> dict[str, Any]:
    """Withdraw a live approval so the gate can no longer act on it.

    The gate already refused revoked/expired approvals — it just had no way to
    become revoked: no writer, no column. Revoking an APPROVED row also steps
    it back to NEEDS_APPROVAL (APPROVED → NEEDS_APPROVAL is a legal hop).
    """
    store = store or get_store()
    pub = store.get_publication(publication_id)
    if not pub:
        raise KeyError(f"publication not found: {publication_id}")
    _require_project_scope(pub, project_id, what="publication")
    approval = store.latest_approval(publication_id)
    if not approval:
        raise ValueError("this publication has no approval to revoke")
    if approval.get("revoked_at"):
        raise ValueError("this approval is already revoked")
    revoked = {**approval, "status": "revoked", "revoked_at": _now(),
               "note": f"revoked by {by}: {reason}" if reason else f"revoked by {by}"}
    store.save_approval(revoked)
    if str(pub.get("status")) == "SCHEDULED":
        pub = _advance(store, pub, "APPROVED", "NEEDS_APPROVAL")
    elif str(pub.get("status")) == "APPROVED":
        pub = _advance(store, pub, "NEEDS_APPROVAL")
    attempt = store.add_attempt(publication_id, "approval", "revoked",
                               detail=f"by {by}: {reason}")
    store.finish_attempt(attempt, "done")
    return {"publication": store.get_publication(publication_id),
            "approval": store.latest_approval(publication_id)}


def publish(publication_id: str, *, store: DistributionStore | None = None,
            evidence_dir: Path | str | None = None,
            social_publish: Callable[..., Any] | None = None,
            form_operator: Any | None = None, retry: bool = False,
            project_id: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Execute a publication through the only adapter its destination allows.

    MANUAL prepares a package and publishes nothing. A social destination is
    delegated to NAVIG Social. Anything else — a directory form we have not
    reviewed — refuses rather than guessing.

    Safety rules: a row that already reached SUBMITTED / PENDING_REVIEW /
    PUBLISHED is never re-posted (verify or record instead), and a
    RETRYABLE_ERROR row requires verification — or an explicit ``retry=True`` —
    before another attempt, so an uncertain result can never double-post.
    """
    store = store or get_store()
    pub = store.get_publication(publication_id)
    if not pub:
        raise KeyError(f"publication not found: {publication_id}")
    _require_project_scope(pub, project_id, what="publication")

    status = str(pub.get("status") or "")
    if status in ("PUBLISHED", "SUBMITTED", "PENDING_REVIEW", "ARCHIVED"):
        return {"ok": status == "PUBLISHED", "published": status == "PUBLISHED",
                "error": f"this publication is already {status} — it will not be submitted again",
                "hint": "check it with `publish verify`, or record the operator's own "
                        "submission with `publish record --url <public-page>`",
                "publication": pub}
    if status == "SCHEDULED" and pub.get("scheduled_for") and not _is_due(str(pub["scheduled_for"]), now):
        return {"ok": False, "published": False, "scheduled": True,
                "error": f"this publication is scheduled for {pub['scheduled_for']} — not due yet",
                "hint": "`publish due` submits it once the time has passed",
                "publication": pub}
    if status == "RETRYABLE_ERROR" and not retry:
        check = verify_publication(publication_id, store=store) if pub.get("url") else None
        if check and (check.get("publication") or {}).get("status") == "PUBLISHED":
            return {"ok": True, "published": True, "already_live": True,
                    "verification": check.get("verification"),
                    "publication": check.get("publication"),
                    "note": "the previous attempt had already landed; verified instead of re-posting"}
        return {"ok": False, "published": False,
                "error": "the previous attempt ended with an uncertain result — "
                         "verify before retrying",
                "hint": "run `publish verify` (or re-check the destination), then retry "
                        "explicitly with --retry once you know nothing was posted",
                "publication": store.get_publication(publication_id)}

    project = store.get_project(pub["project_id"]) or {}
    channel = store.get_channel(pub["channel_id"]) or {}
    identity = store.get_identity(pub["identity_id"]) or {}
    content = store.get_content(str(pub.get("content_id") or "")) if pub.get("content_id") else None
    if not content:
        raise ValueError("the publication has no content document")
    pc = store.get_project_channel(pub["project_id"], pub["channel_id"])
    pub_policy = store.get_setting("publication_policy") or policy.default_policy()
    approval = store.latest_approval(publication_id)

    report = gates.evaluate(
        project=project, channel=channel, project_channel=pc, content=content,
        identity=identity, approval=approval, pub_policy=pub_policy,
        publications=store.list_publications(project_id=pub["project_id"]),
        existing_key=False, is_update=bool(pub.get("is_update")),
        scheduled_for=str(pub.get("scheduled_for") or ""),
        **_gate_settings(),
    )
    if not report.ok:
        attempt = store.add_attempt(publication_id, "gate", "blocked",
                                   detail=json.dumps(gates.redact_report(report)["blockers"])[:2000])
        store.finish_attempt(attempt, "done")
        approval_blocked = any(b["check"] == "approval" for b in report.blockers)
        return {"ok": False, "published": False,
                "error": ("approval required" if approval_blocked
                          else report.blockers[0]["detail"] if report.blockers else "blocked"),
                "publication": store.get_publication(publication_id),
                "gate": report.to_dict()}

    # A BLOCKED row whose gate now passes re-enters the machine honestly:
    # BLOCKED → NEEDS_APPROVAL (→ APPROVED only when the mode or an approval allows it).
    if status == "BLOCKED":
        if report.mode == policy.AUTO or approval:
            pub = _advance(store, pub, "NEEDS_APPROVAL", "APPROVED")
        else:
            pub = _advance(store, pub, "NEEDS_APPROVAL")
            return {"ok": False, "published": False, "mode": report.mode,
                    "error": "the gate passes again — re-approve it before submitting",
                    "publication": store.get_publication(publication_id),
                    "gate": report.to_dict()}
        status = str(pub["status"])

    body = content_mod.plain_text(content_mod.normalise_blocks(content["blocks"]))
    assets = (content.get("meta") or {}).get("assets") or []
    # `pub.destination` is the PROMOTED link (canonical URL + channel ref) — what
    # goes into the submission. Where the operator/browser goes to submit it is the
    # channel's own submission page; the two differ whenever the content has a
    # canonical_url, so a transport must never open the promoted page instead.
    promoted = str(pub.get("destination") or "")
    submit_to = str(channel.get("submit_url") or channel.get("url") or promoted)

    if report.mode == policy.MANUAL:
        package = adapters.build_manual_package(
            channel=channel, identity=identity, content=content, body=body,
            destination=submit_to, assets=assets, link=promoted or None)
        directory = Path(evidence_dir) if evidence_dir else _evidence_dir()
        path = adapters.build_evidence(channel_id=str(channel.get("id")), step="manual-package",
                                      detail=adapters.render_manual_package(package),
                                      evidence_dir=directory)
        attempt = store.add_attempt(publication_id, "manual-package", "prepared",
                                   detail=f"evidence: {path.name}")
        store.finish_attempt(attempt, "done")
        store.save_publication({**pub, "receipt": {**(pub.get("receipt") or {}),
                                                  "manual_package": str(path)}})
        return {"ok": True, "published": False, "mode": policy.MANUAL,
                "manual_package": adapters.render_manual_package(package),
                "evidence": str(path),
                "publication": store.get_publication(publication_id),
                "gate": report.to_dict()}

    if report.mode == policy.APPROVAL and not approval:
        return {"ok": False, "published": False, "mode": report.mode,
                "error": "approval required", "gate": report.to_dict(),
                "publication": store.get_publication(publication_id)}

    provider = social_provider_for(channel)
    if provider:
        if social_publish is None:
            return {"ok": False, "published": False, "mode": report.mode,
                    "error": "NAVIG Social transport is not wired into this caller",
                    "hint": "run it from `navig distribution publish run` or the OS app — "
                            "both pass the Social transport",
                    "publication": store.get_publication(publication_id),
                    "gate": report.to_dict()}
        pub = _advance(store, pub, "SUBMITTING")
        attempt = store.add_attempt(publication_id, "social-publish", "running",
                                   detail=f"provider {provider}")
        result = dict(social_publish(content=content, body=body, channel=channel,
                                     identity=identity,
                                     destination=str(pub.get("destination") or "")) or {})
        if result.get("error"):
            # Transport errors can embed tokens; never store them raw.
            result["error"] = content_mod.redact(str(result["error"]))[:500]
        store.finish_attempt(attempt, "done" if result.get("ok") else "failed",
                            detail=str(result.get("error") or "")[:500])
        receipt = {**(pub.get("receipt") or {}), **result}
        if result.get("ok") and result.get("url"):
            pub = _advance(store, store.get_publication(publication_id) or pub,
                           "SUBMITTED", "PUBLISHED",
                           fields={"url": result.get("url"), "published_at": _now(),
                                   "receipt": receipt})
        elif result.get("ok"):
            # Submitted, but no public URL came back — honestly SUBMITTED, not
            # PUBLISHED and not an error.
            pub = _advance(store, store.get_publication(publication_id) or pub,
                           "SUBMITTED", fields={"receipt": receipt})
        elif result.get("blocked"):
            # A refusal no retry can fix (the identity's account cannot post here).
            pub = _advance(store, store.get_publication(publication_id) or pub,
                           "BLOCKED",
                           fields={"receipt": receipt,
                                   "notes": str(result.get("error") or "")[:300] or pub.get("notes")})
        else:
            pub = _advance(store, store.get_publication(publication_id) or pub,
                           "RETRYABLE_ERROR",
                           fields={"receipt": receipt,
                                   "notes": str(result.get("error") or "")[:300] or pub.get("notes")})
        if result.get("ok"):
            from . import settings as module_settings
            from .social_bridge import mirror_receipt

            if module_settings.load()["auto_mirror_receipts"]:
                mirror_receipt(store.get_publication(publication_id) or pub, result)
        final = store.get_publication(publication_id) or pub
        _record_publication_event(
            store, final,
            kind="published" if final.get("status") == "PUBLISHED"
            else "publish_submitted" if final.get("status") == "SUBMITTED"
            else "publish_failed")
        return {"ok": bool(result.get("ok")), "published": final.get("status") == "PUBLISHED",
                "mode": report.mode, "receipt": result,
                "publication": final}

    # A reviewed form map is the only other transport. It needs a live, authorized
    # browser session — never launched automatically, because the operator chooses
    # the identity and the profile.
    from . import form_adapter

    if form_adapter.available(channel):
        if form_operator is None:
            return {"ok": False, "published": False, "mode": report.mode,
                    "error": "a reviewed adapter exists; open it in an authorized browser profile to submit",
                    "needs_operator": True,
                    "publication": store.get_publication(publication_id),
                    "gate": report.to_dict()}
        from .cdp_operator import OperatorError, destination_lock

        # One submission per destination at a time, across processes (CLI and
        # OS app). Taken BEFORE the SUBMITTING hop: a busy destination leaves the
        # row exactly where it was.
        try:
            lock = destination_lock(str(channel.get("id") or ""))
            lock.__enter__()
        except OperatorError as exc:
            return {"ok": False, "published": False, "mode": report.mode, "busy": True,
                    "error": str(exc), "publication": store.get_publication(publication_id)}
        try:
            pub = _advance(store, pub, "SUBMITTING")
            attempt = store.add_attempt(publication_id, "form-adapter", "running",
                                       detail=str(channel.get("id")))
            # submit_to: the review fix — manual packages and form runs target the
            # channel's SUBMISSION URL, not the stored destination.
            result = form_adapter.run_sync(channel=channel, content=content, body=body,
                                           destination=submit_to,
                                           identity=identity, operator=form_operator,
                                           assets=assets, mode=report.mode)
        finally:
            lock.__exit__(None, None, None)
        detail = str(result.get("error") or result.get("stage"))[:400]
        if result.get("error"):
            detail = content_mod.redact(detail)
        store.finish_attempt(attempt, "done" if result.get("ok") else "failed", detail=detail)
        # A driver failure can happen after the submit click: that outcome is
        # uncertain, so it must be verified before any retry. Map, safety,
        # preview and challenge stops happen before the click: BLOCKED.
        target = ("SUBMITTED" if result.get("ok")
                  else "RETRYABLE_ERROR" if result.get("stage") == "driver" else "BLOCKED")
        pub = _advance(store, store.get_publication(publication_id) or pub, target,
                       fields={"receipt": {**(pub.get("receipt") or {}), "form": result}})
        return {"ok": bool(result.get("ok")), "published": False, "mode": report.mode,
                "receipt": result, "publication": store.get_publication(publication_id)}

    # No reviewed adapter for this destination, and it is not a social network we
    # already publish through. Refuse instead of pretending.
    attempt = store.add_attempt(publication_id, "adapter", "refused",
                               detail="no reviewed adapter for this destination")
    store.finish_attempt(attempt, "done")
    pub = _advance(store, pub, "BLOCKED",
                   fields={"notes": "no reviewed adapter for this destination: "
                                    "submit manually and record the url"})
    return {"ok": False, "published": False, "mode": report.mode,
            "error": "no reviewed adapter for this destination",
            "hint": "prepare it as a manual package, submit it yourself, then record the public URL",
            "gate": report.to_dict(),
            "publication": store.get_publication(publication_id)}


def _parse_instant(value: str) -> datetime | None:
    raw = str(value or "").strip().replace("Z", "+00:00")
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _scheduled_for(value: Any) -> str | None:
    """Normalise a requested publication time to UTC ISO, or refuse a bad one."""
    if value in (None, ""):
        return None
    moment = _parse_instant(str(value))
    if moment is None:
        raise ValueError(f"scheduled_for must be an ISO date-time, got {value!r}")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_due(value: str, now: datetime | None = None) -> bool:
    moment = _parse_instant(value)
    return moment is None or moment <= (now or datetime.now(timezone.utc))


def publish_due(*, store: DistributionStore | None = None, dry_run: bool = False,
                social_publish: Callable[..., Any] | None = None,
                now: datetime | None = None, limit: int = 25) -> dict[str, Any]:
    """Submit every SCHEDULED publication whose approved time has passed.

    Each row still goes through :func:`publish` — the gate, the approval binding
    (content hash, identity, destination, time) and every safety rule apply. A
    row the gate refuses stays where it is and is reported, never forced.
    """
    store = store or get_store()
    moment = now or datetime.now(timezone.utc)
    rows = sorted((p for p in store.list_publications(status="SCHEDULED")
                   if _is_due(str(p.get("scheduled_for") or ""), moment)),
                  key=lambda p: str(p.get("scheduled_for") or ""))
    limit = max(1, limit)
    report: list[dict[str, Any]] = []
    moved = 0
    for row in rows:
        # A refused row stays SCHEDULED and costs no budget, so a queue of blocked
        # ones cannot starve the rows behind it.
        if moved >= limit:
            break
        if dry_run:
            moved += 1
            report.append({"id": row["id"], "project_id": row["project_id"],
                           "scheduled_for": row.get("scheduled_for"), "would_publish": True})
            continue
        result = publish(row["id"], store=store, social_publish=social_publish, now=moment)
        final = result.get("publication") or {}
        moved += final.get("status") != "SCHEDULED"
        report.append({"id": row["id"], "project_id": row["project_id"],
                       "scheduled_for": row.get("scheduled_for"),
                       "ok": bool(result.get("ok")), "status": final.get("status"),
                       "error": result.get("error")})
    return {"due": len(report), "dry_run": dry_run,
            "checked_at": moment.strftime("%Y-%m-%dT%H:%M:%SZ"), "results": report}


def _advance(store: DistributionStore, pub: dict[str, Any], *targets: str,
             fields: dict[str, Any] | None = None) -> dict[str, Any]:
    """Move a publication through legal single-step transitions, saving each hop.

    Every production status write goes through here (or through
    assert_transition in approve/reject) so the journal can never show a
    transition the state machine forbids. ``fields`` are applied on the final
    hop (or as a plain save when no hop is needed).
    """
    current = str(pub.get("status") or "")
    row = dict(pub)
    for index, target in enumerate(targets):
        last = index == len(targets) - 1
        if current == target and not (last and fields):
            continue
        states.assert_transition(current, target)
        row = {**row, "status": target}
        if last and fields:
            row.update(fields)
        store.save_publication(row)
        current = target
    if fields and not targets:
        row = {**row, **fields}
        store.save_publication(row)
    return row


def mark_published(publication_id: str, *, url: str, note: str | None = None,
                   verify: bool = True, store: DistributionStore | None = None,
                   project_id: str | None = None) -> dict[str, Any]:
    """Record the operator's own submission, after checking the URL resolves."""
    store = store or get_store()
    pub = store.get_publication(publication_id)
    if not pub:
        raise KeyError(f"publication not found: {publication_id}")
    _require_project_scope(pub, project_id, what="publication")
    try:
        urls.normalize_url(url)
    except urls.UrlError as exc:
        raise ValueError(str(exc)) from exc
    if urls.canonical_key(url) == urls.canonical_key(str(pub.get("destination") or url)):
        raise ValueError("that is the submission form URL, not the published page URL")
    check = verify_url(url) if verify else {"ok": True, "status": None}
    current = str(pub.get("status") or "")
    receipt = {**(pub.get("receipt") or {}), "verification": check}
    if check["ok"]:
        fields = {"url": url, "published_at": _now(), "last_verified": _now(),
                  "notes": note or pub.get("notes"), "receipt": receipt}
        if current == "PUBLISHED":
            hops: tuple[str, ...] = ()
        elif current in ("SUBMITTED", "PENDING_REVIEW"):
            hops = ("PUBLISHED",)
        else:
            # DRAFTED (manual package), APPROVED, SCHEDULED, RETRYABLE_ERROR …
            hops = ("SUBMITTING", "SUBMITTED", "PUBLISHED")
    else:
        fields = {"url": url, "last_verified": _now(),
                  "notes": note or pub.get("notes"), "receipt": receipt}
        if current == "PUBLISHED":
            hops = ("NEEDS_UPDATE",)
        elif current in ("SUBMITTED", "PENDING_REVIEW"):
            hops = ("RETRYABLE_ERROR",)
        elif current in ("RETRYABLE_ERROR", "NEEDS_UPDATE"):
            hops = ()
        else:
            hops = ("SUBMITTING", "RETRYABLE_ERROR")
    final = _advance(store, pub, *hops, fields=fields)
    status = str(final.get("status") or "")
    attempt = store.add_attempt(publication_id, "record", status.lower(),
                               detail=f"{url} ({check.get('status')})")
    store.finish_attempt(attempt, "done")
    if status == "PUBLISHED" and current != "PUBLISHED":
        _record_publication_event(store, final, kind="published")
    return {"publication": store.get_publication(publication_id), "verification": check}


def verify_url(url: str, *, timeout: float = 8.0) -> dict[str, Any]:
    """HEAD (then GET) a public URL. Honest about what could not be checked."""
    for method in ("HEAD", "GET"):
        request = urllib.request.Request(url, method=method,
                                         headers={"User-Agent": "NAVIG-Distribution/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return {"ok": 200 <= response.status < 400, "status": response.status,
                        "checked_at": _now(), "method": method}
        except urllib.error.HTTPError as exc:
            if exc.code in {403, 405, 429} and method == "HEAD":
                continue
            return {"ok": False, "status": exc.code, "checked_at": _now(), "method": method}
        except Exception as exc:  # noqa: BLE001 — network variance is not a crash
            return {"ok": False, "status": None, "error": str(exc)[:200],
                    "checked_at": _now(), "checked": False}
    return {"ok": False, "status": None, "checked_at": _now(), "checked": False}


def verify_publication(publication_id: str,
                       store: DistributionStore | None = None,
                       project_id: str | None = None) -> dict[str, Any]:
    store = store or get_store()
    pub = store.get_publication(publication_id)
    if not pub:
        raise KeyError(f"publication not found: {publication_id}")
    _require_project_scope(pub, project_id, what="publication")
    if not pub.get("url"):
        return {"ok": False, "error": "no published URL recorded yet", "publication": pub}
    check = verify_url(str(pub["url"]))
    current = str(pub.get("status") or "")
    fields = {"last_verified": _now(),
              "receipt": {**(pub.get("receipt") or {}), "verification": check}}
    if check["ok"]:
        if current == "PUBLISHED":
            hops: tuple[str, ...] = ()
        elif current in ("SUBMITTED", "PENDING_REVIEW", "NEEDS_UPDATE"):
            hops = ("PUBLISHED",)
        else:
            # RETRYABLE_ERROR (uncertain attempt with a URL) or a pre-submit row
            # whose recorded URL is live: the page exists, so it IS published.
            hops = ("SUBMITTING", "SUBMITTED", "PUBLISHED")
    else:
        hops = ("NEEDS_UPDATE",) if current == "PUBLISHED" else ()
    final = _advance(store, pub, *hops, fields=fields)
    if final.get("status") == "PUBLISHED" and current != "PUBLISHED":
        _record_publication_event(store, final, kind="published")
    return {"publication": store.get_publication(publication_id), "verification": check}


def _record_publication_event(store: DistributionStore, pub: dict[str, Any], *, kind: str) -> None:
    store.add_event({
        "project_id": pub["project_id"],
        "campaign_id": pub.get("campaign_id"),
        "channel_id": pub.get("channel_id"),
        "publication_id": pub["id"],
        "kind": kind,
        "value": 1,
        "url": pub.get("url"),
        "ref": urls.read_ref(str(pub.get("destination") or "")),
        "utm": {},
        "source": "distribution",
        "occurred_at": _now(),
    })


def _evidence_dir() -> Path:
    from navig.platform import paths

    directory = paths.data_dir() / "distribution" / "evidence"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def social_provider_for(channel: dict[str, Any]) -> str | None:
    """Which NAVIG Social provider (if any) can carry this destination."""
    platform = str(channel.get("platform") or "")
    mapping = {
        "reddit": "reddit",
        "telegram": "telegram",
        "discord": "discord",
        # A project's own accounts. YouTube has no text-post API (video goes through
        # `navig social upload`), and NAVIG Social has no TikTok or VK publisher.
        "instagram": "instagram",
        "facebook": "facebook",
        "youtube": None,
        "tiktok": None,
        "mastodon": None,
        "lemmy": None,
        "vk": None,
        "newsletter": None,
        "forum": None,
        "civic-network": None,
        "editorial": None,
        "web-directory": None,
        "social": None,
        "community": None,
        "code-community": "devto" if "dev.to" in str(channel.get("url") or "") else None,
    }
    return mapping.get(platform)


# ── analytics ───────────────────────────────────────────────────────────────

def analytics(project_id: str, store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    project = store.get_project(project_id)
    if not project:
        raise KeyError(f"project not found: {project_id}")
    publications = [p for p in store.list_publications(project_id=project_id)]
    summary = store.analytics_summary(project_id)
    funnel = (project.get("attribution") or {}).get("funnel") or []
    recorded = set(summary)
    return {
        "project": {"id": project["id"], "name": project["name"]},
        "publications": len(publications),
        "published": len([p for p in publications if p["status"] == "PUBLISHED"]),
        "by_channel": _count_by(publications, "channel_id"),
        "by_mode": _count_by(publications, "mode"),
        "by_status": _count_by(publications, "status"),
        "events": summary,
        "funnel": [
            {"step": step, "measured": step in recorded,
             "value": summary.get(step, {}).get("total") if step in recorded else None}
            for step in funnel
        ] or [{"step": "not configured", "measured": False, "value": None}],
        "not_measured": [
            name for name in ("visits", "conversions", "referrals")
            if name not in recorded
        ],
        "note": ("Only events this app actually received are shown. A step with no data "
                 "reads 'not measured', never zero."),
    }


def _count_by(rows: list[dict[str, Any]], key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        value = str(row.get(key) or "unknown")
        counts[value] = counts.get(value, 0) + 1
    return counts


def record_event(payload: dict[str, Any], store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    project_id = str(payload.get("project_id") or "")
    if not store.get_project(project_id):
        raise KeyError(f"project not found: {project_id}")
    ref = str(payload.get("ref") or "") or urls.read_ref(str(payload.get("url") or ""))
    channel_id = payload.get("channel_id")
    if not channel_id and ref and store.get_channel(ref):
        # ref is the channel slug (prepare attaches it); map visit → channel.
        channel_id = ref
    event = {
        "project_id": project_id,
        "campaign_id": payload.get("campaign_id"),
        "channel_id": channel_id,
        "publication_id": payload.get("publication_id"),
        "kind": str(payload.get("kind") or "visit"),
        "value": float(payload.get("value") or 1),
        "url": payload.get("url"),
        "ref": ref or None,
        "utm": payload.get("utm") or {},
        "source": str(payload.get("source") or "manual"),
        "occurred_at": str(payload.get("occurred_at") or _now()),
    }
    event_id = store.add_event(event)
    return {"id": event_id, **event}


def _expire_due_posts() -> int:
    """Park NAVIG Social scheduled posts past their expiry.

    This is the caller `expire_due()` never had (mission §10): expiry parks
    rows, it never publishes, and a Social-store failure must not kill a
    maintenance pass — it is logged, not swallowed silently.
    """
    from datetime import datetime, timezone

    try:
        from navig.store.scheduled_posts import get_scheduled_posts

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return int(get_scheduled_posts().expire_due(now))
    except Exception:  # noqa: BLE001 — maintenance continues; the log is the receipt
        import logging

        logging.getLogger(__name__).exception("distribution: expire_due pass failed")
        return 0


def maintenance(store: DistributionStore | None = None, *,
                recompute: bool = True) -> dict[str, Any]:
    """One maintenance pass: stale verifications, score recompute, expiry.

    The single implementation behind `navig distribution maintain` and
    `POST /maintain` (they used to duplicate each other).
    """
    from . import settings as module_settings

    store = store or get_store()
    stale_days = int(module_settings.load()["stale_days"])
    stale: list[dict[str, Any]] = []
    unverified = 0
    for channel in store.list_channels(limit=1000):
        age = gates.days_since(channel.get("verified_at"))
        if age is None:
            unverified += 1
        elif age > stale_days:
            stale.append({"id": channel["id"], "name": channel["name"],
                          "verified_at": channel.get("verified_at"), "age_days": age})
    recomputed = recompute_scores(store) if recompute else 0
    return {"recomputed_pairs": recomputed,
            "stale_channels": stale,
            "unverified_channels": unverified,
            "expired_scheduled_posts": _expire_due_posts(),
            "stale_days": stale_days,
            "policy": policy_summary(store)}
