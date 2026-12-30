"""Channel intelligence — project ↔ channel eligibility, scored and explained.

A channel is not "good" or "bad"; it is good *for a project*. This module turns
one researched channel record plus one project profile into:

* an **eligibility** verdict (``eligible`` / ``conditional`` / ``ineligible``),
* a **fit score** with the reasons that produced it,
* the **content types** that destination actually accepts,
* the **publication mode** the destination permits (see :mod:`policy`).

Every number here is explainable in the UI. The score is a ranking heuristic over
researched facts — not a measurement — and the reasons travel with it so nobody
mistakes a 72 for a fact.
"""

from __future__ import annotations

from typing import Any

from . import policy

#: Channel category → the content forms that category accepts.
CONTENT_TYPES: dict[str, list[str]] = {
    "game-directory": ["listing", "description", "screenshots"],
    "browser-game-directory": ["listing", "playable-build"],
    "startup-directory": ["listing", "description", "screenshots"],
    "ai-directory": ["listing", "description", "screenshots"],
    "software-directory": ["listing", "description", "screenshots"],
    "community": ["discussion", "article", "showcase"],
    "editorial": ["pitch", "article", "press-kit"],
    "civic-network": ["invitation", "announcement", "article"],
    "social": ["short-post", "thread"],
    "devlog": ["devlog", "article"],
    "creator": ["portfolio", "showcase"],
    "audio-directory": ["listing", "episode", "description"],
    "ecommerce": ["product-listing", "description"],
}

#: Platform → the minimum useful content form.
PLATFORM_TYPES: dict[str, list[str]] = {
    "reddit": ["discussion", "article"],
    "forum": ["discussion", "article"],
    "code-community": ["article", "repository"],
    "newsletter": ["pitch", "article"],
    "telegram": ["short-post"],
    "discord": ["announcement"],
    "mastodon": ["short-post"],
    "lemmy": ["discussion"],
    "vk": ["short-post", "article"],
    "editorial": ["pitch", "article"],
    "civic-network": ["invitation", "announcement"],
    "web-directory": ["listing", "description"],
}

_WEIGHTS = {
    "category": 45,
    "audience": 20,
    "language": 8,
    "confidence_high": 10,
    "confidence_medium": 5,
    "verification": 7,
    "submit_route": 5,
    "risk_medium": -8,
    "risk_high": -25,
    "low_confidence": -6,
    "not_verified": -20,
}


def _words(value: Any) -> set[str]:
    if isinstance(value, str):
        return {w for w in value.lower().replace(",", " ").split() if len(w) > 2}
    return {w for item in value or [] for w in str(item).lower().replace(",", " ").split() if len(w) > 2}


def _audience_overlap(project: dict[str, Any], channel: dict[str, Any]) -> float:
    p, c = _words(project.get("audiences")), _words(channel.get("audience"))
    if not p or not c:
        return 0.0
    return len(p & c) / max(1, len(p))


def content_types_for(channel: dict[str, Any]) -> list[str]:
    types = list(CONTENT_TYPES.get(str(channel.get("category") or ""), []))
    for extra in PLATFORM_TYPES.get(str(channel.get("platform") or ""), []):
        if extra not in types:
            types.append(extra)
    return types or ["description"]


def evaluate(
    project: dict[str, Any],
    channel: dict[str, Any],
    *,
    publication_policy: dict[str, Any] | None = None,
    requested_mode: str | None = None,
) -> dict[str, Any]:
    """Score one channel for one project. Pure function — no I/O."""
    pub_policy = publication_policy or policy.default_policy()
    reasons: list[str] = []
    exclusions: list[str] = []
    score = 0

    category = str(channel.get("category") or "")
    allowed = set(project.get("allowed_channels") or [])
    forbidden = set(project.get("forbidden_channels") or [])
    eligibility = "eligible"

    # ── hard exclusions ────────────────────────────────────────────────────
    if str(project.get("status")) == "needs-classification" or str(project.get("category")) in ("", "unknown"):
        return {
            "project_id": project.get("id"),
            "channel_id": channel.get("id"),
            "eligibility": "ineligible",
            "fit_score": 0,
            "fit_band": "low",
            "content_types": [],
            "mode": policy.MANUAL,
            "reasons": ["the project is not classified yet — rank nothing until it is"],
            "exclusions": ["classify the product before planning any channel"],
            "automation": 0,
            "priority": 3,
        }
    if channel.get("status") == "INELIGIBLE":
        eligibility = "ineligible"
        exclusions.append(channel.get("disqualifier") or "channel is marked ineligible by research")
    owner = str(channel.get("owner_project") or "")
    if owner and owner != str(project.get("id") or ""):
        eligibility = "ineligible"
        exclusions.append(f"this is {owner}'s own account — no other project posts there")
    if category in forbidden:
        eligibility = "ineligible"
        exclusions.append(f"project forbids '{category}' destinations")
    for flag in channel.get("disqualifiers") or []:
        if flag in (project.get("constraints") or []):
            eligibility = "ineligible"
            exclusions.append(f"requirements conflict: {flag}")

    # ── fit ────────────────────────────────────────────────────────────────
    if category in allowed:
        score += _WEIGHTS["category"]
        reasons.append(f"category '{category}' is a project focus")
    elif allowed:
        score += -10
        reasons.append(f"category '{category}' is outside the project's declared focus")

    overlap = _audience_overlap(project, channel)
    if overlap:
        gained = round(_WEIGHTS["audience"] * min(1.0, overlap * 2))
        score += gained
        reasons.append(f"audience overlap {overlap:.0%}")

    if str(channel.get("language") or "en") in (project.get("languages") or ["en"]):
        score += _WEIGHTS["language"]
        reasons.append(f"language '{channel.get('language')}' is supported")
    elif str(channel.get("language")) == "multi":
        score += _WEIGHTS["language"] // 2
        reasons.append("multilingual destination")

    confidence = str(channel.get("confidence") or "low")
    if confidence == "high":
        score += _WEIGHTS["confidence_high"]
        reasons.append("research confidence high (guidelines page read)")
    elif confidence == "medium":
        score += _WEIGHTS["confidence_medium"]
    else:
        score += _WEIGHTS["low_confidence"]
        reasons.append("research confidence low — re-verify before use")

    if channel.get("verified_at"):
        score += _WEIGHTS["verification"]
    if channel.get("submit_url"):
        score += _WEIGHTS["submit_route"]
    else:
        reasons.append("no known submission route — needs discovery")

    risk = str(channel.get("risk") or "medium")
    if risk == "high":
        score += _WEIGHTS["risk_high"]
    elif risk == "medium":
        score += _WEIGHTS["risk_medium"]
    if channel.get("status") and channel["status"] != "VERIFIED":
        score += _WEIGHTS["not_verified"]
        reasons.append(f"channel status is {channel['status']}")

    score = max(0, min(100, score))
    band = "high" if score >= 70 else "medium" if score >= 40 else "low"

    # ── conditional needs ──────────────────────────────────────────────────
    submission = str(channel.get("submission_type") or "unknown")
    if eligibility != "ineligible":
        if channel.get("account_required"):
            eligibility = "conditional"
            reasons.append("requires an account on the destination")
        if submission in {"application", "email-pitch", "paid-listing", "invite-only"}:
            eligibility = "conditional"
            reasons.append(f"submission type '{submission}' needs a human decision")
        if str(channel.get("cost")) == "paid":
            eligibility = "conditional"
            reasons.append("paid destination")
        if channel.get("contractual"):
            eligibility = "conditional"
            reasons.append("destination imposes contractual terms")
        if str(channel.get("ai_policy")) == "prohibited":
            exclusions.append("destination prohibits AI-generated content")

    mode, mode_reasons = policy.resolve_mode(
        channel,
        policy=pub_policy,
        project_ceiling=(project.get("approval_policy") or {}).get("max_risk_for_auto"),
        requested=requested_mode,
    )

    if eligibility == "ineligible" and mode != policy.MANUAL:
        mode = policy.MANUAL

    return {
        "project_id": project.get("id"),
        "channel_id": channel.get("id"),
        "eligibility": eligibility,
        "fit_score": score,
        "fit_band": band,
        "content_types": content_types_for(channel),
        "mode": mode,
        "reasons": reasons + mode_reasons,
        "exclusions": exclusions,
        "automation": 1 if mode == policy.AUTO else 0,
        "priority": 1 if band == "high" else 2 if band == "medium" else 3,
    }


def rank(
    project: dict[str, Any],
    channels: list[dict[str, Any]],
    *,
    publication_policy: dict[str, Any] | None = None,
    eligibility_filter: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Evaluate + rank a channel set for a project. The "best N places" answer."""
    evaluated = [evaluate(project, c, publication_policy=publication_policy) for c in channels]
    rows = [
        {**ev, "channel": c}
        for ev, c in zip(evaluated, channels)
        if eligibility_filter is None or ev["eligibility"] == eligibility_filter
    ]
    rows.sort(key=lambda r: (-r["fit_score"], r["channel"].get("name") or ""))
    return rows[:limit]
