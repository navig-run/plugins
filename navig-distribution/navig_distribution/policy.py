"""Publication policy — the one place that decides AUTO / APPROVAL / MANUAL.

The rule is deliberately conservative and boring:

* **MANUAL** is the default. It applies when the destination says nothing about
  automation, forbids it, is manual-only, is a Reddit/HN-style community, costs
  money, carries a contract, or is risky. A public form is NOT permission for a
  bot.
* **APPROVAL** applies only when the destination *explicitly* permits automated
  submission, the risk is at or below the project ceiling, and the run is a
  normal self-serve form. The agent prepares everything; a human approves the
  exact bytes.
* **AUTO** applies only when the destination is on the operator's committed
  allowlist AND every other condition holds. The allowlist ships **empty** on
  purpose — an unattended publish is an owner decision recorded in a file, never
  a side effect of a scheduled job.

Nothing in this module invents a destination's policy: it reads the researched
``automation_policy`` field and refuses to upgrade it.
"""

from __future__ import annotations

from typing import Any

AUTO = "auto"
APPROVAL = "approval"
MANUAL = "manual"

MODES = (AUTO, APPROVAL, MANUAL)

#: Kinds of destination where autonomous submission is never acceptable.
MANUAL_SUBMISSION_TYPES = {
    "email-pitch",
    "invite-only",
    "none",
    "unknown",
}

#: Risk levels that can never be automated, whatever the site says.
AUTOMATION_BLOCKING_RISK = {"high"}

_RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "unknown": 2}


def _max_risk_rank(max_risk: str) -> int:
    return _RISK_ORDER.get(str(max_risk), 1)


def resolve_mode(
    channel: dict[str, Any],
    *,
    policy: dict[str, Any],
    project_ceiling: str | None = None,
    requested: str | None = None,
) -> tuple[str, list[str]]:
    """Return ``(mode, reasons)`` for one channel under one policy.

    ``reasons`` is the audit trail shown in the UI — the operator must be able
    to see *why* a destination is manual without reading this file.
    """
    reasons: list[str] = []
    cid = str(channel.get("id") or "")
    automation = str(channel.get("automation_policy") or "unknown").lower()
    risk = str(channel.get("risk") or "medium").lower()
    submission = str(channel.get("submission_type") or "unknown").lower()

    manual_ids = {str(x) for x in policy.get("manualChannels") or []}
    allowlist = {str(x) for x in policy.get("autoAllowlist") or []}
    never = {str(x) for x in policy.get("neverPublish") or []}
    max_risk = project_ceiling or str(policy.get("maxRiskForAuto") or "low")

    if cid in never:
        return MANUAL, ["channel is on the never-publish list"]
    if cid in manual_ids:
        reasons.append("channel is on the operator's manual-only list")
    if automation in {"manual-only", "prohibited"}:
        reasons.append(f"destination policy: automation {automation}")
    elif automation != "allowed":
        reasons.append("destination has not stated that automation is acceptable")
    if submission in MANUAL_SUBMISSION_TYPES:
        reasons.append(f"submission type '{submission}' needs a human")
    if risk in AUTOMATION_BLOCKING_RISK:
        reasons.append("destination risk is high")
    elif _RISK_ORDER.get(risk, 2) > _max_risk_rank(max_risk):
        reasons.append(f"risk '{risk}' exceeds the project ceiling '{max_risk}'")
    if str(channel.get("cost") or "free") in {"paid"} and automation == "allowed":
        reasons.append("paid destination — a human confirms the spend")

    if reasons:
        # An explicit "approved for approval" request can only ever reach APPROVAL,
        # never AUTO: the human is the point of APPROVAL.
        mode = APPROVAL if (
            requested == APPROVAL
            and not reasons_are_hard(channel, policy=policy, project_ceiling=max_risk)
        ) else MANUAL
        return mode, reasons

    if cid in allowlist and automation == "allowed":
        return AUTO, ["destination permits automation and is on the auto allowlist"]

    return APPROVAL, ["destination permits automation; a human approves the exact bytes"]


def reasons_are_hard(channel: dict[str, Any], *, policy: dict[str, Any],
                     project_ceiling: str) -> bool:
    """True when a channel can never be upgraded to APPROVAL by request alone."""
    cid = str(channel.get("id") or "")
    automation = str(channel.get("automation_policy") or "unknown").lower()
    if cid in {str(x) for x in policy.get("neverPublish") or []}:
        return True
    if cid in {str(x) for x in policy.get("manualChannels") or []}:
        return True
    if automation in {"manual-only", "prohibited", "unknown"}:
        return True
    return str(channel.get("risk") or "medium").lower() in AUTOMATION_BLOCKING_RISK


def default_policy() -> dict[str, Any]:
    """The policy a fresh install gets: everything manual, nothing auto.

    Mirrors SCHEMA's audited ``policy.json`` in spirit, without its channel ids:
    the ids arrive with the imported dataset.
    """
    return {
        "autoAllowlist": [],
        "manualChannels": [],
        "neverPublish": [],
        "maxRiskForAuto": "low",
        "notes": [
            "MANUAL is the default for any destination whose automation stance is unknown.",
            "APPROVAL is reserved for destinations that explicitly permit automated submission.",
            "AUTO requires an explicit allowlist entry committed by the operator.",
        ],
    }
