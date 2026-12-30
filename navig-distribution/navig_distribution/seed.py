"""Seed import — SCHEMA's audited channel research becomes one project among many.

The migration is a *transform*, not a copy: SCHEMA's JSON is camelCase, its
``campaign`` field on a channel is a **phase id** (not a campaign id), its
identities are labels only, and its scores were never stored (they are a pure
function of the record and the clock). So:

* channels keep their ids, urls, evidence and verdicts, mapped to snake_case;
* phases are imported as phases, and campaign↔channel links are derived through
  ``campaign.distributionTargets`` — the real join the old code never performed;
* eligibility is computed per project at import time and stored WITH its
  reasons, so the UI never has to re-derive why a channel scored what it did;
* drafts and journal rows are imported with their legacy ids and legacy hashes
  preserved in ``legacy_*`` columns, so nothing claims to have been created by
  this app;
* every run records a digest and counts in ``seed_runs`` — an import you cannot
  audit is an import you cannot trust.

The dataset ships with the plugin, so the app never needs the SCHEMA checkout at
runtime.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from . import content as content_mod
from . import eligibility, policy
from .store import DistributionStore, utcnow

DATA = Path(__file__).parent / "data" / "seed"

CHANNEL_FIELDS = {
    "submitUrl": "submit_url",
    "trafficNote": "traffic_note",
    "activityNote": "activity_note",
    "submissionType": "submission_type",
    "accountRequired": "account_required",
    "selfPromoPolicy": "self_promo_policy",
    "aiPolicy": "ai_policy",
    "automationPolicy": "automation_policy",
    "mediaRequirements": "media_requirements",
    "riskReasons": "risk_reasons",
    "narrativeAngle": "narrative_angle",
    "contentFormat": "content_format",
    "verifySourceUrl": "verify_source_url",
    "verifiedAt": "verified_at",
    "ownerProject": "owner_project",
    "socialAccount": "social_account",
    "socialTarget": "social_target",
}

CAMPAIGN_FIELDS = {
    "productDependency": "product_dependency",
    "technicalFeasibility": "technical_feasibility",
    "productionCost": "production_cost",
    "conversionEvent": "conversion_event",
    "evidenceRequirements": "evidence_requirements",
    "mainRisk": "main_risk",
    "smallestTestableRelease": "smallest_testable_release",
    "distributionTargets": "distribution_targets",
}


def _read(name: str) -> Any:
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def digest(*names: str) -> str:
    h = hashlib.sha256()
    for name in sorted(names):
        path = DATA / name
        if path.exists():
            h.update(name.encode())
            h.update(path.read_bytes())
    return h.hexdigest()[:16]


def _snake(record: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in record.items():
        column = mapping.get(key, key)
        if column == "account_required" and value is not None:
            value = 1 if value else 0
        out[column] = value
    return out


def import_channels(store: DistributionStore) -> int:
    records = _read("channels.json")
    for record in records:
        row = _snake(record, CHANNEL_FIELDS)
        row.setdefault("created_at", utcnow())
        store.save_channel(row)
        if record.get("verifySourceUrl"):
            store.add_source({
                "id": store.source_id(record["id"], record["verifySourceUrl"],
                                   record.get("verifiedAt") or ""),
                "channel_id": record["id"],
                "url": record["verifySourceUrl"],
                "kind": "guidelines",
                "finding": record.get("activityNote"),
                "confidence": record.get("confidence") or "low",
                "fetched_at": record.get("verifiedAt") or utcnow(),
            })
    return len(records)


def import_projects(store: DistributionStore) -> int:
    for project in _read("projects.json"):
        store.save_project(project)
    return len(_read("projects.json"))


def import_identities(store: DistributionStore) -> int:
    for identity in _read("identities.json"):
        store.save_identity(identity)
    for legacy in (_read("schema-accounts.json").get("identities") or []):
        existing = store.get_identity(str(legacy.get("id")))
        if existing:
            continue
        store.save_identity({
            "id": legacy["id"],
            "project_id": "schema",
            "label": legacy.get("label") or legacy["id"],
            "kind": legacy.get("kind") or "world",
            "authorized": 1 if legacy.get("authorized") else 0,
            "platforms": [],
            "languages": ["en"],
            "voice": {},
            "restrictions": [],
            "note": legacy.get("note"),
        })
    return len(store.list_identities())


def import_phases(store: DistributionStore) -> int:
    phases = _read("phases.json").get("phases") or []
    for position, phase in enumerate(phases):
        store.upsert("phases", {"id": phase["id"]}, {
            "id": phase["id"],
            "letter": phase.get("letter"),
            "name": phase.get("name") or phase["id"],
            "purpose": phase.get("purpose"),
            "exit_criterion": phase.get("exitCriterion"),
            "position": position,
        })
    return len(phases)


CAMPAIGN_COLUMNS = {
    "id", "project_id", "name", "objective", "audience", "regions", "languages",
    "status", "thesis", "success_criteria", "budget_cents", "starts_at", "ends_at",
    "created_at", "updated_at",
}


def import_campaigns(store: DistributionStore) -> int:
    records = _read("campaigns.json")
    channels = store.list_channels(limit=1000)
    by_phase: dict[str, list[str]] = {}
    for channel in channels:
        phase = str(channel.get("campaign") or "")
        by_phase.setdefault(phase, []).append(str(channel["id"]))
    for record in records:
        row = _snake(record, CAMPAIGN_FIELDS)
        targets = row.pop("distribution_targets", []) or []
        row.pop("defined", None)
        row.pop("assets", None)
        row.update({
            "id": record["id"],
            "project_id": "schema",
            "name": record.get("name") or record["id"],
            "status": record.get("status") or "proposal",
            "objective": record.get("thesis") or "",
            "audience": record.get("audience") or "",
            "thesis": record.get("thesis"),
            "success_criteria": [record.get("conversionEvent")] if record.get("conversionEvent") else [],
            "budget_cents": 0,
            "regions": [],
            "languages": ["en"],
            "created_at": utcnow(),
            "updated_at": utcnow(),
        })
        store.save_campaign({k: v for k, v in row.items() if k in CAMPAIGN_COLUMNS})
        linked: list[str] = []
        for phase in targets:
            linked.extend(by_phase.get(str(phase), []))
        if linked:
            store.set_campaign_channels(record["id"], sorted(set(linked)))
    return len(records)


def import_policy(store: DistributionStore) -> dict[str, Any]:
    raw = _read("publication-policy.json")
    current = store.get_setting("publication_policy") or policy.default_policy()
    merged = {
        "autoAllowlist": raw.get("autoAllowlist") or current.get("autoAllowlist") or [],
        "manualChannels": raw.get("manualChannels") or current.get("manualChannels") or [],
        "neverPublish": raw.get("neverPublish") or current.get("neverPublish") or [],
        "maxRiskForAuto": raw.get("maxRiskForAuto") or current.get("maxRiskForAuto") or "low",
        "notes": list(raw.get("notes") or []) + list(current.get("notes") or []),
    }
    store.set_setting("publication_policy", merged)
    store.set_setting("schema_unavailable_identities",
                      _read("schema-accounts.json").get("unavailable") or [])
    return merged


def compute_eligibility(store: DistributionStore) -> int:
    """Score every project × channel pair, storing the verdict and the reasons."""
    pub_policy = store.get_setting("publication_policy") or policy.default_policy()
    channels = store.list_channels(limit=1000)
    projects = store.list_projects()
    count = 0
    for project in projects:
        for channel in channels:
            evaluated = eligibility.evaluate(project, channel, publication_policy=pub_policy)
            store.save_project_channel(str(project["id"]), str(channel["id"]), {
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
                "verified_by": "seed-import",
            })
            count += 1
    return count


def _blocks_from_body(title: str, body: str) -> list[dict[str, Any]]:
    """Derive an ordered block list from a legacy flat body.

    The old engine stored one string with ``\\n\\n`` between paragraphs; the new
    editor needs addressable blocks. Splitting is lossless (joining the blocks
    with two newlines reproduces the body), which is what makes the imported
    draft editable paragraph by paragraph without changing its meaning.
    """
    blocks: list[dict[str, Any]] = []
    if title:
        blocks.append(content_mod.make_block("headline", title))
    for paragraph in [p.strip() for p in (body or "").split("\n\n") if p.strip()]:
        if paragraph.startswith(("http://", "https://")) and "\n" not in paragraph:
            blocks.append(content_mod.make_block("link", paragraph))
        else:
            blocks.append(content_mod.make_block("paragraph", paragraph))
    return blocks


def import_drafts(store: DistributionStore) -> int:
    count = 0
    for path in sorted((DATA / "drafts").glob("*.json")):
        draft = json.loads(path.read_text(encoding="utf-8"))
        blocks = _blocks_from_body(str(draft.get("title") or ""), str(draft.get("body") or ""))
        meta = {
            "canonical_url": draft.get("canonicalUrl"),
            "destination": draft.get("destination"),
            "narrative": draft.get("narrative"),
            "campaign": draft.get("campaignId"),
            "assets": draft.get("assets") or [],
            "imported": True,
            "legacy_id": draft.get("id"),
        }
        content_id = f"cnt_{draft['id']}"
        store.save_content({
            "id": content_id,
            "project_id": "schema",
            "campaign_id": draft.get("campaignId"),
            "channel_id": draft.get("channelId"),
            "title": draft.get("title") or "",
            "kind": "article",
            "locale": draft.get("language") or "en",
            "status": "NEEDS_APPROVAL",
            "blocks": blocks,
            "meta": meta,
            "content_hash": content_mod.content_hash(str(draft.get("title") or ""), blocks, meta),
            "legacy_hash": draft.get("contentHash"),
            "legacy_id": draft.get("id"),
            "version": int(draft.get("contentVersion") or 1),
            "created_at": draft.get("createdAt") or utcnow(),
        }, author="import:sc/network", reason="imported from SCHEMA")
        count += 1
    return count


def import_journal(store: DistributionStore) -> int:
    path = DATA / "journal.jsonl"
    if not path.exists():
        return 0
    count = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        publication_id = f"pub_{entry.get('id') or entry.get('idempotencyKey')}"
        mapping = {
            "published": "PUBLISHED",
            "pending-review": "PENDING_REVIEW",
            "rejected": "REJECTED",
            "blocked": "BLOCKED",
            "retryable-error": "RETRYABLE_ERROR",
            "abandoned": "ARCHIVED",
        }
        store.save_publication({
            "id": publication_id,
            "project_id": "schema",
            "campaign_id": entry.get("campaignId"),
            "channel_id": entry.get("channelId"),
            "content_id": None,
            "content_version": entry.get("contentVersion"),
            "content_hash": entry.get("contentHash"),
            "identity_id": entry.get("identityId") or "world-schema",
            "account_ref": None,
            "destination": entry.get("destination"),
            "mode": str(entry.get("mode") or "MANUAL").lower(),
            "status": mapping.get(str(entry.get("outcome")), "BLOCKED"),
            "is_update": 1 if entry.get("isUpdate") else 0,
            "url": entry.get("publicUrl"),
            "published_at": entry.get("at"),
            "scheduled_for": None,
            "approval_id": entry.get("approvalId"),
            "idempotency_key": entry.get("idempotencyKey") or "",
            "legacy_id": entry.get("id"),
            "receipt": {
                "outcome": entry.get("outcome"),
                "error_category": entry.get("errorCategory"),
                "error": entry.get("error"),
                "retry_count": entry.get("retryCount"),
                "evidence_ref": (str(entry.get("evidenceRef") or "").replace("\\", "/").split("/")[-1]
                                 or None),
                "submitted_url": entry.get("submittedUrl"),
                "imported": True,
            },
            "metrics": {},
            "notes": entry.get("notes"),
            "created_at": entry.get("at") or utcnow(),
        })
        store.add_attempt(publication_id, "import", "recorded",
                          detail=f"legacy outcome: {entry.get('outcome')}")
        count += 1
    return count


def import_all(store: DistributionStore, *, force: bool = False) -> dict[str, Any]:
    """Run the whole import. Idempotent: a second run changes nothing but counts."""
    channels_before = store.count_channels()
    if channels_before and not force:
        existing = store.list_seeds()
        if existing:
            return {
                "applied": False,
                "reason": "already imported",
                "channels": channels_before,
                "seed_runs": len(existing),
            }

    counts = {
        "projects": import_projects(store),
        "identities": import_identities(store),
        "phases": import_phases(store),
        "channels": import_channels(store),
        "campaigns": import_campaigns(store),
        "project_channels": compute_eligibility(store),
        "contents": import_drafts(store),
        "publications": import_journal(store),
    }
    store.set_setting("publication_policy", import_policy(store))
    run = {
        "id": f"seed_{digest('channels.json', 'campaigns.json', 'projects.json')}",
        "source": "SCHEMA packages/distribution (sch8ma/network)",
        "source_ref": "packages/distribution/data + .dev/distribution",
        "digest": digest("channels.json", "campaigns.json", "projects.json", "identities.json"),
        "counts": counts,
        "applied": 1,
        "created_at": utcnow(),
    }
    store.record_seed(run)
    return {"applied": True, **{k: v for k, v in run.items() if k != "applied"}}
