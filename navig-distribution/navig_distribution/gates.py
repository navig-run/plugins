"""The gate — every publication passes through it, and it fails closed.

Fifteen checks, in the order the mission names them. A blocker means "not this
time", with a sentence the operator can act on. A warning means "you should know
this before you say yes".

Nothing here decides *how* to publish; it decides *whether* the app may. The
adapters (see :mod:`adapters`) never re-open the question — they execute.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import content as content_mod
from . import lint, localize, policy, urls
from .content import SECRET_PATTERNS, redact

STALE_DAYS = 120


def _now() -> datetime:
    return datetime.now(timezone.utc)


def days_since(iso: str | None, now: datetime | None = None) -> int | None:
    if not iso:
        return None
    raw = str(iso).strip().replace("Z", "+00:00")
    for candidate in (raw, raw[:10]):
        try:
            dt = datetime.fromisoformat(candidate)
            break
        except ValueError:
            continue
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, ((now or _now()) - dt).days)


def is_past(iso: str | None, now: datetime | None = None) -> bool:
    """True only when the instant is strictly in the past.

    ``days_since`` clamps future dates to 0, which cannot tell "expires
    tomorrow" from "expired today" — approval expiry needs the real instant
    (the old ``days_since(...) >= 0`` read every fresh approval as expired).
    """
    if not iso:
        return False
    raw = str(iso).strip().replace("Z", "+00:00")
    for candidate in (raw, raw[:10]):
        try:
            dt = datetime.fromisoformat(candidate)
            break
        except ValueError:
            continue
    else:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt <= (now or _now())


@dataclass
class GateReport:
    ok: bool = True
    mode: str = policy.MANUAL
    adapter: str = "manual"
    blockers: list[dict[str, str]] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)

    def block(self, check: str, detail: str) -> None:
        self.ok = False
        self.blockers.append({"check": check, "detail": detail})

    def warn(self, check: str, detail: str) -> None:
        self.warnings.append({"check": check, "detail": detail})

    def passed(self, check: str, detail: str = "") -> None:
        self.checks.append({"check": check, "ok": True, "detail": detail})

    def failed(self, check: str, detail: str) -> None:
        self.checks.append({"check": check, "ok": False, "detail": detail})

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "adapter": self.adapter,
            "blockers": self.blockers,
            "warnings": self.warnings,
            "checks": self.checks,
        }


def idempotency_key(*, project_id: str, channel_id: str, destination: str,
                    identity_id: str, content_hash: str) -> str:
    """The same act is the same project, channel, destination, identity and bytes.

    The project segment keeps two projects' byte-identical acts as two rows.
    Editing one character changes the hash, so a retry after an edit is a new
    act by construction — which is exactly what the journal needs to show.
    """
    import hashlib

    try:
        dest = urls.canonical_key(destination)
    except urls.UrlError:
        dest = (destination or "").strip()
    raw = f"{project_id}|{channel_id}|{dest}|{identity_id}|{content_hash}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def evaluate(
    *,
    project: dict[str, Any],
    channel: dict[str, Any],
    project_channel: dict[str, Any] | None,
    content: dict[str, Any] | None,
    identity: dict[str, Any] | None,
    approval: dict[str, Any] | None,
    pub_policy: dict[str, Any],
    publications: list[dict[str, Any]] | None = None,
    existing_key: bool = False,
    is_update: bool = False,
    require_approval: bool = True,
    stale_days: int = STALE_DAYS,
    mode_ceiling: str | None = None,
    scheduled_for: str | None = None,
) -> GateReport:
    rep = GateReport()
    pubs = publications or []
    pc = project_channel or {}
    blocks = (content or {}).get("blocks") or []
    text = content_mod.plain_text(blocks)
    title = str((content or {}).get("title") or "")

    # 1. project identity — the content belongs to the project claiming it
    if not content:
        rep.block("project_identity", "there is no content document to publish")
        rep.failed("project_identity", "missing content")
    elif content.get("project_id") != project.get("id"):
        rep.block("project_identity", "the content belongs to a different project")
        rep.failed("project_identity", "project mismatch")
    else:
        rep.passed("project_identity", "content belongs to this project")

    # 2. product facts — fabrication, canon, sealed names
    canon = project.get("canon") or {}
    lint_result = lint.lint_copy(text, project=project,
                                 surface="listing" if str(channel.get("platform")) == "web-directory" else "article")
    if not lint_result["ok"]:
        for finding in lint_result["errors"][:6]:
            rep.block("product_facts", f"{finding['detail']}"
                      + (f" ('{finding['match']}')" if finding.get("match") else ""))
        rep.failed("product_facts", f"{len(lint_result['errors'])} copy error(s)")
    else:
        rep.passed("product_facts", "no fabricated or unverified claims")
    for warning in lint_result["warnings"]:
        rep.warn("product_facts", warning["detail"])
    if canon.get("claims_required") and not (project.get("claims") or []):
        rep.block("product_facts", "the project has no recorded claims to write from")
    if title:
        limit = localize.check_limits("headline60", title)
        if not limit["ok"]:
            rep.warn("product_facts", f"headline is {limit['length']} characters (limit {limit['limit']})")

    # 3. destination eligibility
    eligibility = str(pc.get("eligibility") or "conditional")
    if eligibility == "ineligible":
        reasons = "; ".join(pc.get("exclusions") or []) or "the project is not eligible for this destination"
        rep.block("destination_eligibility", reasons)
        rep.failed("destination_eligibility", "ineligible")
    elif channel.get("status") in {"INELIGIBLE", "BLOCKED"}:
        rep.block("destination_eligibility",
                  f"channel status is {channel.get('status')}: {channel.get('disqualifier') or 'no reason recorded'}")
        rep.failed("destination_eligibility", "channel not usable")
    else:
        rep.passed("destination_eligibility", f"eligibility is {eligibility}")

    # 4. current policy — staleness and route
    age = days_since(channel.get("verified_at"))
    if age is None:
        rep.warn("policy", "the channel has no verification date; re-verify before submitting")
    elif age > stale_days:
        rep.block("policy", f"the destination was verified {age} days ago (limit {stale_days}); re-verify it first")
        rep.failed("policy", "stale verification")
    if not channel.get("submit_url") and str(channel.get("submission_type")) != "self-serve-form":
        rep.warn("policy", "no confirmed submission route — discovery is still open")
    if not rep.checks or rep.checks[-1].get("check") != "policy":
        rep.passed("policy", "destination policy is current")

    # 5. identity authorization
    if not identity:
        rep.block("identity", "no publishing identity selected")
    elif not identity.get("authorized"):
        rep.block("identity", f"identity '{identity.get('label')}' is not authorized")
    elif identity.get("project_id") not in (None, project.get("id")):
        rep.block("identity", f"identity '{identity.get('label')}' belongs to another project")
    else:
        rep.passed("identity", f"acting as {identity.get('label')}")

    # 6. language
    locale = str((content or {}).get("locale") or "en")
    if locale not in (project.get("languages") or ["en"]):
        rep.block("language", f"the project does not publish in '{locale}'")
    channel_language = str(channel.get("language") or "en")
    if channel_language != "multi" and channel_language != locale:
        rep.warn("language", f"destination language is '{channel_language}', content is '{locale}'")
    glossary = localize.load_glossary()
    locale_result = localize.validate_locale(text, locale, glossary)
    if not locale_result["ok"]:
        for finding in locale_result["findings"]:
            if finding["severity"] == "error":
                rep.block("language", finding["detail"])
    else:
        rep.passed("language", f"locale {locale} passes the glossary")

    # 7. content quality — length + structure
    kind = str((content or {}).get("kind") or "article")
    minimum = 40 if kind == "short-post" else 120
    if len(text.strip()) < minimum:
        rep.block("content_quality", f"the copy is {len(text.strip())} characters (minimum {minimum} for {kind})")
    if any(b.get("kind") == "headline" for b in blocks) is False and not title:
        rep.block("content_quality", "the document has no headline")
    if not rep.blockers or not any(b["check"] == "content_quality" for b in rep.blockers):
        rep.passed("content_quality", "length and structure are publishable")

    # 8. duplicates
    published_here = [p for p in pubs if p.get("channel_id") == channel.get("id")
                      and str(p.get("status")) == "PUBLISHED" and p.get("url")]
    if published_here and not is_update:
        rep.block("duplicate", f"this project already publishes there ({published_here[0].get('url')}); "
                              "update that listing instead of posting again")
    else:
        rep.passed("duplicate", "no published duplicate")

    # 9. links
    canonical = str(((content or {}).get("meta") or {}).get("canonical_url") or "")
    link_errors: list[str] = []
    if canonical:
        try:
            urls.normalize_url(canonical)
        except urls.UrlError as exc:
            link_errors.append(str(exc))
        if urls.read_ref(canonical) is None:
            rep.warn("links", "the published link carries no ref — visits will be unattributable")
    for url in re.findall(r"https?://[^\s<>\)\]]+", text):
        try:
            urls.normalize_url(url)
        except urls.UrlError as exc:
            link_errors.append(str(exc))
    for problem in link_errors:
        rep.block("links", problem)
    if not link_errors:
        rep.passed("links", "all links are absolute")

    # 10. assets
    assets = list(((content or {}).get("meta") or {}).get("assets") or [])
    needs_media = "screenshot" in str(channel.get("media_requirements") or "").lower() or \
                  "icon" in str(channel.get("media_requirements") or "").lower()
    if needs_media and not assets:
        rep.warn("assets", "the destination asks for an icon or screenshots and none are attached")
    else:
        rep.passed("assets", f"{len(assets)} asset(s) attached")

    # 11. privacy and secrets
    leaks = [m.group(0)[:4] + "…" for pattern in SECRET_PATTERNS for m in pattern.finditer(text)]
    if leaks:
        rep.block("secrets", f"the copy contains what looks like a credential ({', '.join(leaks)})")
    else:
        rep.passed("secrets", "no credential-shaped strings")

    # 12/13. approval + mode
    mode, mode_reasons = policy.resolve_mode(
        channel, policy=pub_policy,
        project_ceiling=(project.get("approval_policy") or {}).get("max_risk_for_auto"),
    )
    pc_mode = pc.get("mode")
    if pc_mode and pc_mode != mode:
        # A per-project override may only ever LOWER automation, never raise it.
        if pc_mode == policy.MANUAL or (pc_mode == policy.APPROVAL and mode == policy.AUTO):
            mode = pc_mode
            mode_reasons = mode_reasons + [f"project override: {pc_mode}"]
    # The module setting is a ceiling too: it can only lower what the app proposes.
    if mode_ceiling == policy.MANUAL and mode != policy.MANUAL:
        mode = policy.MANUAL
        mode_reasons = mode_reasons + ["module setting: manual only"]
    rep.mode = mode
    rep.adapter = "manual" if mode == policy.MANUAL else "form"

    if approval:
        live = str(approval.get("status")) == "approved" and not approval.get("revoked_at")
        expired = is_past(approval.get("expires_at"))
        approved_url = str(approval.get("final_url") or "")
        if not live:
            rep.block("approval", "the approval record is not live")
        if expired:
            rep.block("approval", "the approval has expired")
        if approval.get("content_hash") != (content or {}).get("content_hash"):
            rep.block("approval", "the approval covers different content than this version")
        if approval.get("identity_id") != (identity or {}).get("id"):
            rep.block("approval", "the approval was given for a different identity")
        if (scheduled_for is not None
                and (approval.get("scheduled_for") or None) != (scheduled_for or None)):
            rep.block("approval", "the approval was given for a different publication time")
        if canonical and approved_url:
            try:
                if urls.canonical_key(approved_url) != urls.canonical_key(canonical):
                    rep.block("approval", "the approval was given for a different destination")
            except urls.UrlError:
                rep.block("approval", "the approved destination is not a valid URL")
        if not any(b["check"] == "approval" for b in rep.blockers):
            rep.passed("approval", "approval matches destination, identity and content hash")
    elif mode == policy.APPROVAL:
        if require_approval:
            rep.block("approval", "this destination requires a human approval before submission")
        else:
            rep.warn("approval", "this destination requires a human approval before submission")
    elif mode == policy.MANUAL:
        rep.warn("approval", "manual mode: the operator performs the final submission")
    elif mode == policy.AUTO:
        # resolve_mode only returns AUTO for a channel on the operator's committed
        # allowlist that states automation is acceptable — that IS the approval.
        rep.passed("approval", "on the operator's auto allowlist")

    if mode == policy.AUTO and str(channel.get("automation_policy")) != "allowed":
        rep.block("mode", "AUTO requires the destination to state that automation is acceptable")
    if mode == policy.AUTO and str(channel.get("risk")) == "high":
        rep.block("mode", "a high-risk destination is never automated")
    for reason in mode_reasons:
        rep.warn("mode", reason)

    # 14. idempotency
    key = idempotency_key(
        project_id=str((project or {}).get("id") or ""),
        channel_id=str(channel.get("id") or ""),
        destination=canonical or str(channel.get("submit_url") or channel.get("url") or ""),
        identity_id=str((identity or {}).get("id") or ""),
        content_hash=str((content or {}).get("content_hash") or ""),
    )
    if existing_key:
        rep.block("idempotency", "this exact act is already recorded in the journal")
    else:
        rep.passed("idempotency", f"key {key[:12]}…")
    rep.checks.append({"check": "idempotency_key", "ok": True, "detail": key})

    # 15. journal readiness
    status = str((content or {}).get("status") or "")
    if not content:
        rep.block("journal", "no document to record")
    elif status in {"DRAFT", "draft"}:
        rep.warn("journal", "the document is still a draft; mark it ready before submitting")
    else:
        rep.passed("journal", f"document status '{status or 'unknown'}' can be journalled")

    rep.ok = not rep.blockers
    return rep


def redact_report(report: GateReport) -> dict[str, Any]:
    """Gate output destined for a log, a receipt or a screenshot — redacted."""
    payload = report.to_dict()
    for row in payload["blockers"] + payload["warnings"]:
        row["detail"] = redact(row["detail"])
    for row in payload["checks"]:
        row["detail"] = redact(str(row.get("detail") or ""))
    return payload
