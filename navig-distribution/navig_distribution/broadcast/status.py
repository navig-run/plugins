"""What is the publication state of this broadcast? One read-only answer.

Three sources, merged and never confused with each other:

* the project's own state — ``_schedule.json``, ``_pending/``, ``_posted.jsonl``,
  ``out/contracts/*.json``: what the operator decided;
* NAVIG's Studio view — the post, its approval state and the per-network
  receipts: what actually happened;
* this plugin's transport health — whether NAVIG can be reached at all.

Nothing here writes. A disagreement between the local ledger and NAVIG is the
single most useful signal this module produces (``warn``): it means two writers
are touching the same campaign.
"""

from __future__ import annotations

import json
from typing import Any

from . import contract as CT
from . import schedule as S
from . import transport as T
from .workspace import BroadcastWorkspace

# exit codes, mirroring the CLI contract: found · not found · degraded
FOUND = 0
NOT_FOUND = 1
DEGRADED = 2


def _local_receipt(ws: BroadcastWorkspace, content_id: str) -> dict | None:
    for row in S.receipts(ws):
        if row.get("content_id") == content_id:
            return row
    return None


def _pending_for(ws: BroadcastWorkspace, content_id: str) -> dict | None:
    cur = S.current_pending(ws)
    if cur and cur.get("content_id") == content_id:
        return cur
    return None


def snapshot(ws: BroadcastWorkspace, content_id: str) -> dict[str, Any]:
    """The §2-style envelope for one content id."""
    envelope: dict[str, Any] = {
        "content_id": content_id,
        "post_id": None,
        "version": None,
        "validation": {"ok": True, "errors": []},
        "approval": None,
        "networks": [],
        "receipts": [],
        "manual_handoff": [],
        "warn": None,
        "transport": {"enabled": T.enabled(), "reachable": None},
        "source": "navig-distribution/broadcast",
    }
    manifest = CT.read_contract(ws, content_id)
    if manifest is not None:
        errors = CT.validate(ws, manifest)
        envelope["validation"] = {"ok": not errors, "errors": errors}
    remote = T.status(content_id)
    local_receipt = _local_receipt(ws, content_id)
    pending = _pending_for(ws, content_id)
    if remote is not None:
        envelope["transport"]["reachable"] = not remote.get("degraded")
        if remote.get("degraded"):
            envelope["warn"] = f"NAVIG did not answer: {remote['degraded']}"
        else:
            envelope["post_id"] = remote.get("post_id")
            envelope["version"] = remote.get("version")
            envelope["approval"] = remote.get("approval")
            envelope["receipts"] = remote.get("receipts") or []
            envelope["networks"] = remote.get("networks") or []
    if manifest is not None:
        envelope["content_hash"] = manifest.get("content_hash")
        envelope["manifest_version"] = manifest.get("version")
        for dest in manifest.get("destinations") or []:
            if dest.get("publish_mode") == "manual_handoff":
                envelope["manual_handoff"].append({
                    "network": dest.get("network"),
                    "account": dest.get("account"),
                    "state": dest.get("state"),
                    "media": [m.get("path") for m in manifest.get("media") or []
                              if f"variant:{dest.get('network')}" in
                              (m.get("role") or "")],
                })
    if pending is not None:
        envelope["pending"] = {"slot": pending["slot"]["id"],
                               "content_hash": pending.get("content_hash"),
                               "version": pending.get("version"),
                               "reviewable": True}
    if local_receipt is not None:
        envelope["local_receipt"] = local_receipt
    # the tripwire: two writers on one campaign is the failure this tool exists for
    navig_published = any(n.get("state") == "published"
                          for n in envelope["networks"] if isinstance(n, dict))
    if local_receipt and not navig_published and envelope["transport"]["reachable"]:
        envelope["warn"] = ("the channel ledger has a receipt NAVIG does not — "
                            "this campaign was published outside NAVIG "
                            "(second writer)")
    if navig_published and not local_receipt:
        envelope["warn"] = ("NAVIG published this content but the channel ledger "
                            "has no receipt — the scheduled task never ran")
    return envelope


def code_for(envelope: dict[str, Any]) -> int:
    if envelope.get("post_id") or envelope.get("local_receipt") or envelope.get("pending"):
        return FOUND
    if envelope["transport"]["reachable"] is False:
        return DEGRADED
    if envelope.get("content_hash"):
        return FOUND
    return NOT_FOUND


def ledger(ws: BroadcastWorkspace, limit: int = 14) -> list[dict[str, Any]]:
    """Every post the channel will send, with its state — the operator's view."""
    return S.queue_index(ws)[:limit]


def render(envelope: dict[str, Any]) -> list[str]:
    """Human lines for one snapshot (the JSON is for machines)."""
    lines = [f"{envelope['content_id']}"]
    version = envelope.get("version") or {}
    if version:
        lines.append(f"  post {envelope.get('post_id')} · v{version.get('id')} · "
                     f"approval={(envelope.get('approval') or {}).get('state')}")
    elif envelope.get("manifest_version"):
        lines.append(f"  contract v{envelope['manifest_version']} (no post in NAVIG yet)")
    pending = envelope.get("pending")
    if pending:
        lines.append(f"  pending: {pending['slot']} — waiting for review")
    receipt = envelope.get("local_receipt")
    if receipt:
        lines.append(f"  receipt: {receipt.get('at')} · message {receipt.get('message_id')}")
    for network in envelope.get("networks") or []:
        lines.append(f"  {str(network.get('network')):10s} "
                     f"{str(network.get('state')):14s} {network.get('url') or ''}")
    for handoff in envelope.get("manual_handoff") or []:
        lines.append(f"  {str(handoff.get('network')):10s} "
                     f"handoff ({handoff.get('state')}) — upload by hand")
    validation = envelope.get("validation") or {}
    if not validation.get("ok", True):
        lines.append("  invalid: " + "; ".join(validation.get("errors") or []))
    if envelope.get("warn"):
        lines.append(f"  ! {envelope['warn']}")
    return lines


def receipt_summary(ws: BroadcastWorkspace, limit: int = 20) -> dict[str, Any]:
    """One screen for ``status --ledger``: what shipped, what waits, what expired."""
    rows = S.queue_index(ws)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    cur = S.current_pending(ws)
    return {
        "channel": ws.channel,
        "network": ws.network_label,
        "project_id": ws.project_id,
        "campaign_id": ws.campaign_id,
        "schedule_days": len(rows),
        "counts": counts,
        "pending": cur["slot"]["id"] if cur else None,
        "posted": len(S.receipts(ws)),
        "receipts": S.receipts(ws)[-limit:],
        "transport": {"enabled": T.enabled(), "target": T.resolve_target(ws)},
    }


def dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)
