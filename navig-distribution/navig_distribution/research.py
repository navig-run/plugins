"""Research — how a new channel enters the database, and how it ages.

The database grows by evidence, not by enumeration. A record must satisfy the
same contract SCHEMA's research used (33 required fields, absolute URLs, an
enum for every closed vocabulary, and the three cross-field invariants), and it
only becomes a channel when it passes.

The three invariants that matter most:

* ``VERIFIED`` may not carry ``confidence: low`` — a claim without a read is not
  a verification;
* ``INELIGIBLE`` must name its ``disqualifier`` — otherwise the next operator
  re-opens a decision that was already made;
* ``automationPolicy: allowed`` requires ``VERIFIED`` — evidence first, always.

Discovery stays bounded: this module imports what a researcher wrote, records
provenance, and never fetches anything itself.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

from . import eligibility, policy, urls
from .store import DistributionStore, utcnow

PLATFORMS = {
    "web-directory", "forum", "reddit", "mastodon", "lemmy", "discord", "telegram", "vk",
    "editorial", "civic-network", "community", "social", "code-community", "newsletter",
    "instagram", "facebook", "youtube", "tiktok",
}
CATEGORIES = {
    "game-directory", "browser-game-directory", "startup-directory", "ai-directory",
    "community", "editorial", "civic-network", "social", "devlog", "creator", "newsletter",
    "audio-directory", "software-directory", "ecommerce",
}
SUBMISSION_TYPES = {
    "self-serve-form", "application", "email-pitch", "forum-post", "reddit-post", "own-account",
    "hosted-build", "paid-listing", "invite-only", "none", "unknown",
}
AUTOMATION_POLICIES = {"allowed", "manual-only", "prohibited", "unknown"}
RISKS = {"low", "medium", "high"}
CONFIDENCES = {"high", "medium", "low"}
STATUSES = {"DISCOVERED", "RESEARCHING", "VERIFIED", "INELIGIBLE", "BLOCKED"}
LANGUAGES = {"en", "fr", "ru", "de", "multi"}
NARRATIVES = {"A", "B", "C", "D", "E"}

REQUIRED = (
    "id", "platform", "name", "url", "submitUrl", "language", "country", "audience",
    "category", "fit", "trafficNote", "activityNote", "submissionType", "accountRequired",
    "eligibility", "selfPromoPolicy", "aiPolicy", "automationPolicy", "mediaRequirements",
    "cost", "contractual", "moderation", "risk", "riskReasons", "narrativeAngle",
    "contentFormat", "campaign", "verifySourceUrl", "verifiedAt", "confidence", "status",
    "disqualifier", "notes",
)

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T[\d:.]+Z?)?$")
_STRINGS = ("platform", "name", "url", "language", "country", "category", "fit",
            "activityNote", "submissionType", "selfPromoPolicy", "aiPolicy",
            "automationPolicy", "mediaRequirements", "cost", "moderation", "risk",
            "contentFormat", "campaign", "verifySourceUrl", "verifiedAt", "confidence",
            "status", "notes")
_LISTS = ("audience", "eligibility", "riskReasons")
_NULLABLE = ("submitUrl", "trafficNote", "contractual", "disqualifier")


def validate(record: Any, where: str = "<record>") -> list[str]:
    """Every fault in one pass, in the reviewer's words. Empty list = valid."""
    errors: list[str] = []
    if not isinstance(record, dict):
        return [f"{where}: not an object"]

    missing = [key for key in REQUIRED if key not in record]
    if missing:
        errors.append(f"{where}: missing field(s): {', '.join(missing)}")
        return errors

    cid = record.get("id")
    if not isinstance(cid, str) or not _ID_RE.match(cid):
        errors.append(f"{where}: id must be a lowercase kebab slug, got {cid!r}")

    for key in _STRINGS:
        value = record.get(key)
        if not isinstance(value, str) or (key != "notes" and not value.strip()):
            errors.append(f"{where}: {key} must be a non-empty string")
    for key in _LISTS:
        value = record.get(key)
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            errors.append(f"{where}: {key} must be an array of strings")
    for key in _NULLABLE:
        if record.get(key) is not None and not isinstance(record.get(key), str):
            errors.append(f"{where}: {key} must be a string or null")
    if not isinstance(record.get("accountRequired"), (bool, type(None))):
        errors.append(f"{where}: accountRequired must be boolean or null")

    for key, allowed in (("platform", PLATFORMS), ("category", CATEGORIES),
                         ("submissionType", SUBMISSION_TYPES),
                         ("automationPolicy", AUTOMATION_POLICIES), ("risk", RISKS),
                         ("confidence", CONFIDENCES), ("status", STATUSES),
                         ("language", LANGUAGES), ("narrativeAngle", NARRATIVES)):
        value = record.get(key)
        if isinstance(value, str) and value not in allowed:
            errors.append(f"{where}: {key} '{value}' is not one of {sorted(allowed)}")

    for key in ("url", "submitUrl", "verifySourceUrl"):
        value = record.get(key)
        if value is None:
            continue
        try:
            urls.normalize_url(str(value))
        except urls.UrlError as exc:
            errors.append(f"{where}: {key}: {exc}")

    verified = record.get("verifiedAt")
    if isinstance(verified, str) and not _DATE_RE.match(verified):
        errors.append(f"{where}: verifiedAt must be an ISO date, got {verified!r}")

    # ── the cross-field invariants ───────────────────────────────────────
    if record.get("status") == "VERIFIED" and record.get("confidence") == "low":
        errors.append(f"{where}: a VERIFIED record cannot have confidence 'low'")
    if record.get("status") == "INELIGIBLE" and not str(record.get("disqualifier") or "").strip():
        errors.append(f"{where}: an INELIGIBLE record must name its disqualifier")
    if record.get("automationPolicy") == "allowed" and record.get("status") != "VERIFIED":
        errors.append(f"{where}: automation 'allowed' requires status VERIFIED (evidence first)")

    # ── a project's own account (optional fields) ────────────────────────
    owner = record.get("ownerProject")
    if owner is not None and (not isinstance(owner, str) or not _ID_RE.match(owner)):
        errors.append(f"{where}: ownerProject must be a project id slug or null")
    for key in ("socialAccount", "socialTarget"):
        value = record.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            errors.append(f"{where}: {key} must be a non-empty string or null")
    if record.get("submissionType") == "own-account" and not owner:
        errors.append(f"{where}: an own-account channel must name its ownerProject")
    if owner and record.get("submissionType") != "own-account":
        errors.append(f"{where}: ownerProject is only for submissionType 'own-account'")
    return errors


def canonical_key(record: dict[str, Any]) -> str:
    """Identity for dedupe: the submission route, else the homepage, minus tracking."""
    raw = str(record.get("submitUrl") or record.get("url") or "")
    try:
        return urls.canonical_key(raw)
    except urls.UrlError:
        return raw.strip().lower()


def _rank(record: dict[str, Any]) -> tuple[int, str, str]:
    confidence = {"high": 3, "medium": 2, "low": 1}.get(str(record.get("confidence")), 0)
    return (confidence, str(record.get("verifiedAt") or ""), str(record.get("id") or ""))


def dedupe(records: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Collapse records that are the same destination; report every merge."""
    winners: dict[str, dict[str, Any]] = {}
    merges: list[dict[str, str]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        key = canonical_key(record)
        current = winners.get(key)
        if current is None:
            winners[key] = record
            continue
        keep, drop = (record, current) if _rank(record) > _rank(current) else (current, record)
        winners[key] = keep
        merges.append({
            "kept": str(keep.get("id")),
            "dropped": str(drop.get("id")),
            "reason": f"same destination ({key}); kept the better-verified record",
        })
    return list(winners.values()), merges


def load(path: Path | str) -> list[Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        payload = payload.get("channels") or payload.get("records") or []
    return list(payload)


def channel_row(record: dict[str, Any]) -> dict[str, Any]:
    """Contract record → the `channels` table shape (same mapping the import uses)."""
    from .seed import CHANNEL_FIELDS, _snake

    row = _snake(record, CHANNEL_FIELDS)
    if row.get("account_required") is not None:
        row["account_required"] = 1 if row["account_required"] else 0
    return row


def import_records(
    store: DistributionStore,
    records: list[Any],
    *,
    source: str = "research",
    project_ids: list[str] | None = None,
    skip_invalid: bool = False,
    apply: bool = True,
) -> dict[str, Any]:
    """Validate, dedupe and import. Returns counts + the errors it refused on."""
    errors: list[dict[str, str]] = []
    valid: list[dict[str, Any]] = []
    for index, record in enumerate(records):
        where = f"{source}[{index}]"
        problems = validate(record, where)
        if problems:
            errors.extend({"where": where, "error": problem} for problem in problems)
        else:
            valid.append(record)

    if errors and not skip_invalid:
        return {"applied": False, "imported": 0, "valid": len(valid),
                "errors": errors, "reason": "invalid records; nothing was imported"}

    kept, merges = dedupe(valid)
    if not apply:
        return {"applied": False, "dry_run": True, "valid": len(kept), "would_import": len(kept),
                "merges": merges, "errors": errors}

    projects = project_ids or [str(p["id"]) for p in store.list_projects()]
    pub_policy = store.get_setting("publication_policy") or policy.default_policy()
    for record in kept:
        store.save_channel(channel_row(record))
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
        for project_id in projects:
            project = store.get_project(project_id)
            if not project:
                continue
            evaluated = eligibility.evaluate(project, channel_row(record),
                                             publication_policy=pub_policy)
            store.save_project_channel(project_id, str(record["id"]), {
                "eligibility": evaluated["eligibility"],
                "fit_score": evaluated["fit_score"],
                "fit_band": evaluated["fit_band"],
                "content_types": evaluated["content_types"],
                "mode": evaluated["mode"],
                "priority": evaluated["priority"],
                "automation": evaluated["automation"],
                "reasons": evaluated["reasons"],
                "exclusions": evaluated["exclusions"],
                "last_verified": record.get("verifiedAt"),
                "verified_by": f"research:{source}",
            })
    import hashlib

    digest = hashlib.sha256(json.dumps(kept, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    store.record_seed({
        "id": f"research_{digest}",
        "source": source,
        "source_ref": f"{len(records)} record(s) submitted",
        "digest": digest,
        "counts": {"imported": len(kept), "merged": len(merges),
                   "rejected": len(errors), "projects": len(projects)},
        "applied": 1,
        "created_at": utcnow(),
    })
    return {"applied": True, "imported": len(kept), "valid": len(kept),
            "merges": merges, "errors": errors, "digest": digest}


def stale(store: DistributionStore, *, days: int = 120) -> list[dict[str, Any]]:
    """Channels whose verification is older than the window (or missing)."""
    from .gates import days_since

    out: list[dict[str, Any]] = []
    for channel in store.list_channels(limit=1000):
        age = days_since(channel.get("verified_at"))
        if age is None or age > days:
            out.append({"id": channel["id"], "name": channel["name"],
                        "verified_at": channel.get("verified_at"),
                        "age_days": age, "status": channel.get("status")})
    return out


__all__ = [
    "validate", "canonical_key", "dedupe", "load", "import_records", "stale", "channel_row",
    "PLATFORMS", "CATEGORIES", "SUBMISSION_TYPES", "AUTOMATION_POLICIES",
]
