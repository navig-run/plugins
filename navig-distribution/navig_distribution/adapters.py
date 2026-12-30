"""Adapters — what actually happens after the gate says yes.

Three transports, in increasing order of trust:

* **manual** — the app prepares a package (title, body, assets, steps) and the
  operator submits it in their own browser. It publishes nothing, ever. This is
  the correct path for Hacker News, every Reddit community, any destination that
  forbids automation, and any destination whose stance is unknown.
* **form** — a self-serve form, mapped by MEANING. Fields are matched by label
  and placeholder vocabulary, never by position; a required field that cannot be
  matched is a refusal, not a guess.
* **cdp** — an authorized browser profile driven step by step, with a live view,
  a preview requirement ("do not submit blind") and a hard safety assert.

No adapter decides whether it may publish. The gate did.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .content import redact

# ── manual ───────────────────────────────────────────────────────────────────

MANUAL_STEPS = (
    "Open {destination} in your own browser, signed in as {identity}.",
    "Read the page first. If it changed since the research, stop and re-verify the channel.",
    "Paste the title and body unchanged. If you change a sentence, change the draft too.",
    "Attach these files in this order: {assets}.",
    "Submit once. A challenge, a fee or a contract means stop: those are not yours to accept.",
    "Keep the confirmation open until you have copied the PUBLIC url.",
)

MANUAL_RECORD = (
    "paste the public url, not the form url",
    "note the exact time and whether the item is live or in review",
    "note which identity you were signed in as",
    "save a screenshot with any credential blurred, then attach it as evidence",
)


def build_manual_package(*, channel: dict[str, Any], identity: dict[str, Any],
                         content: dict[str, Any], body: str, destination: str,
                         assets: list[dict[str, Any]] | None = None,
                         link: str | None = None) -> dict[str, Any]:
    """Everything a human needs to submit by hand, in the order they need it.

    *destination* is where the human submits (the channel's form); *link* is the
    promoted URL to paste into it (defaults to the content's canonical URL).
    """
    assets = assets or []
    names = ", ".join(str(a.get("path")) for a in assets) or "no files"
    return {
        "channel_id": channel.get("id"),
        "destination": destination,
        "identity": identity.get("label"),
        "title": content.get("title"),
        "body": body,
        "canonical_url": link or (content.get("meta") or {}).get("canonical_url"),
        "assets": assets,
        "steps": [step.format(destination=destination, identity=identity.get("label"),
                              assets=names) for step in MANUAL_STEPS],
        "record_after": list(MANUAL_RECORD),
        "mode": "manual",
        "note": "Prepared for a human. Nothing was submitted and nothing was published.",
    }


def render_manual_package(pkg: dict[str, Any]) -> str:
    """Markdown evidence file — safe to commit, safe to paste, no secrets."""
    lines = [
        f"# Manual publication — {pkg['channel_id']}",
        "",
        f"**Destination:** {pkg['destination']}",
        f"**Identity:** {pkg['identity']}",
        f"**Link:** {pkg['canonical_url'] or '(none)'}",
        "",
        "## Title",
        "```text",
        str(pkg.get("title") or ""),
        "```",
        "",
        "## Body",
        "```text",
        str(pkg.get("body") or ""),
        "```",
        "",
        "## Assets",
    ]
    lines += [f"- {a.get('path')} ({a.get('role') or 'attachment'})" for a in pkg.get("assets") or []]
    if not pkg.get("assets"):
        lines.append("- none")
    lines += ["", "## Steps"]
    lines += [f"{i}. {step}" for i, step in enumerate(pkg["steps"], 1)]
    lines += ["", "## Record afterwards"]
    lines += [f"- {item}" for item in pkg["record_after"]]
    lines += ["", f"_{pkg['note']}_", ""]
    return redact("\n".join(lines))


# ── form matching ────────────────────────────────────────────────────────────

SLOTS = ("title", "shortDescription", "longDescription", "url", "category", "tags",
         "email", "screenshots", "submit")

VOCABULARY: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "title": (("title", "name", "headline", "game name", "product"), ("subject", "label")),
    "shortDescription": (("tagline", "short", "summary", "one line", "brief"), ("description",)),
    "longDescription": (("description", "about", "details", "body", "long", "story"), ("content",)),
    "url": (("url", "website", "link", "homepage", "site"), ("address",)),
    "category": (("category", "genre", "type", "section"), ("tag",)),
    "tags": (("tags", "keywords", "topics"), ("category",)),
    "email": (("email", "contact", "e-mail"), ("address",)),
    "screenshots": (("screenshot", "image", "media", "cover", "icon", "upload"), ("file",)),
    "submit": (("submit", "publish", "send", "add", "create"), ("save", "continue")),
}

TYPE_FIT: dict[str, tuple[str, ...]] = {
    "title": ("text", "search"),
    "shortDescription": ("text", "textarea"),
    "longDescription": ("textarea", "text"),
    "url": ("url", "text"),
    "category": ("select", "radio", "text"),
    "tags": ("text", "select"),
    "email": ("email", "text"),
    "screenshots": ("file",),
    "submit": ("submit", "button"),
}


def match_fields(fields: list[dict[str, Any]]) -> dict[str, Any]:
    """Map semantic slots to page fields. Deterministic, explainable, no guessing."""
    taken: dict[str, str] = {}
    matches: dict[str, dict[str, Any]] = {}
    used: set[str] = set()
    candidates: list[tuple[int, str, dict[str, Any]]] = []

    for field in fields:
        haystack = " ".join(str(field.get(k) or "") for k in
                            ("name", "label", "placeholder", "ariaLabel")).lower()
        for slot in SLOTS:
            strong, weak = VOCABULARY[slot]
            score = 0
            for term in strong:
                if term in haystack:
                    score += 5
                    break
            for term in weak:
                if term in haystack:
                    score += 2
                    break
            if score == 0:
                continue
            if str(field.get("type") or "text") not in TYPE_FIT[slot]:
                score -= 3
            if field.get("required"):
                score += 1
            if score >= 4:
                candidates.append((score, slot, field))

    candidates.sort(key=lambda c: (-c[0], str(c[2].get("name") or "")))
    for score, slot, field in candidates:
        if slot in taken or str(field.get("name")) in used:
            continue
        taken[slot] = str(field.get("name"))
        used.add(str(field.get("name")))
        matches[slot] = {"field": field, "score": score, "confidence": min(1.0, score / 8)}

    unmatched_required = [
        str(f.get("name")) for f in fields
        if f.get("required") and str(f.get("name")) not in used
    ]
    return {
        "matches": matches,
        "unmatchedRequired": unmatched_required,
        "unusedFields": [str(f.get("name")) for f in fields if str(f.get("name")) not in used],
    }


def plan_fill(match: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    """Build the field values to write, or refuse with the reason."""
    blockers: list[str] = []
    if match["unmatchedRequired"]:
        blockers.append("required field(s) could not be matched: "
                        + ", ".join(match["unmatchedRequired"]))
    payload: dict[str, str] = {}
    for slot, entry in match["matches"].items():
        value = values.get(slot)
        field = entry["field"]
        if value in (None, "") and field.get("required"):
            blockers.append(f"'{slot}' is required by the page but has no value")
        if value not in (None, ""):
            payload[str(field.get("name"))] = str(value)
    return {"values": payload, "blockers": blockers}


# ── CDP safety ───────────────────────────────────────────────────────────────

class CdpSafetyError(RuntimeError):
    """Raised before a browser is touched, never after."""


def assert_cdp_safety(*, mode: str, channel: dict[str, Any], destination: str,
                      approved_destination: str | None, debug_port: int | None) -> None:
    """Refuse unsafe browser automation. Order matters: cheapest reason first."""
    if mode == "manual":
        raise CdpSafetyError("manual mode never opens a browser to submit")
    if str(channel.get("automation_policy")) != "allowed":
        raise CdpSafetyError(
            "a public form is not permission for a bot: the destination has not stated "
            "that automated submission is acceptable")
    if str(channel.get("status")) == "INELIGIBLE":
        raise CdpSafetyError("the destination is marked ineligible")
    if not approved_destination:
        raise CdpSafetyError("no approved destination for this run")
    from .urls import canonical_key

    if canonical_key(destination) != canonical_key(approved_destination):
        raise CdpSafetyError("the destination changed after approval")
    if debug_port is not None and not (1024 <= int(debug_port) <= 65535):
        raise CdpSafetyError(f"debug port {debug_port} is outside the allowed range")


def build_evidence(*, channel_id: str, step: str, detail: str,
                   evidence_dir: Path | str) -> Path:
    """Write a redacted evidence file and return its path."""
    directory = Path(evidence_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{channel_id}-{re.sub(r'[^a-z0-9]+', '-', step.lower())}.md"
    path.write_text(redact(f"# {channel_id} — {step}\n\n{detail}\n"), encoding="utf-8")
    return path
