"""Campaigns — a project's multi-phase objective, its tasks, proofs and budget.

A campaign is the durable grouping the Campaign Layer (``core/navig/campaign``
on the campaign-layer branch) introduced, expressed in the tasks engine instead
of a second goal store:

* **one row** in ``campaigns`` owns the phase list, the budgets, the latest
  checkpoint and the receipt journal;
* **tasks** carry ``campaign_id`` + ``phase``, so progress is a query — tasks
  done / tasks total, per phase;
* **a checkpoint** is the shared ``{round, status, done[], next[], evidence[],
  risks[]}`` JSON shape, stored on the row and written to
  ``<workspace>/.navig/campaigns/<id>/checkpoint-<round>.{json,md}``;
* **a verifier** is the operator's shell proof, run with a timeout; only exit 0
  permits completion/advance when the phase's tasks are not all done;
* **receipts** reuse ``navig.contracts.execution_receipt`` when available, and
  every transition is also a redacted event.

The engine owns this outright: checkpoint parsing, the verifier and receipt
building are implemented here, so installing the plugin never depends on an
unmerged core package.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import subprocess
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config as C
from . import engine
from .store import TasksStore
from .timeutil import iso, parse_iso, utcnow

#: Campaign lifecycle. ``done`` and ``blocked`` are terminal; ``paused`` is not.
CAMPAIGN_STATES = ("planned", "active", "paused", "done", "blocked")
TERMINAL_STATES = ("done", "blocked")
#: Campaign-layer terminal reasons (``blocked_reason`` there).
TERMINAL_REASONS = ("done", "blocked", "budget")
#: The shared checkpoint contract.
CHECKPOINT_STATUSES = ("in_progress", "done", "blocked")
#: Where round checkpoints live inside the campaign workspace.
CAMPAIGN_DIR = ".navig/campaigns"
#: Campaign-layer's verifier timeout.
DEFAULT_VERIFY_TIMEOUT_SECONDS = 120


class CampaignError(engine.TasksError):
    """A campaign refusal the operator can act on."""


# ── small helpers ───────────────────────────────────────────────────────────


def _slug(value: str, fallback: str = "campaign") -> str:
    return C.slugify(value) or fallback


def _clean_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(part).strip() for part in value if str(part).strip()]
    return [str(value).strip()] if str(value).strip() else []


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _normalise_phases(phases: Any) -> list[str]:
    values = _clean_list(phases)
    out: list[str] = []
    for item in values:
        name = str(item).strip()
        if name and name not in out:
            out.append(name)
    return out or ["main"]


def _normalise_budgets(
    budgets: dict[str, Any] | None = None,
    *,
    tokens: Any = 0,
    seconds: Any = 0,
    failures: Any = 0,
    hours: Any = None,
) -> dict[str, int]:
    node = dict(budgets or {})
    if hours is not None and not node.get("seconds"):
        node["seconds"] = _as_int(hours) * 3600
    return {
        "tokens": _as_int(node.get("tokens", tokens)),
        "seconds": _as_int(node.get("seconds", seconds)),
        "failures": _as_int(node.get("failures", failures)),
    }


def _data_dir() -> Path:
    try:
        from navig.platform import paths

        return paths.data_dir()
    except Exception:  # noqa: BLE001 — standalone import safety
        return Path.home() / ".navig" / "data"


def default_workspace(store: TasksStore, campaign: dict[str, Any]) -> Path:
    """Project space when configured, else a per-campaign dir under NAVIG data."""
    try:
        project = store.get_project(campaign.get("project_id") or "") or {}
    except Exception:  # noqa: BLE001
        project = {}
    raw = str(project.get("space") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return (
        _data_dir()
        / "tasks"
        / "projects"
        / str(campaign.get("project_id") or "project")
        / "campaigns"
        / str(campaign.get("id") or "campaign")
    )


def campaign_workspace(campaign: dict[str, Any], *, store: TasksStore | None = None) -> Path:
    raw = str(campaign.get("workspace") or "").strip()
    if raw:
        return Path(raw).expanduser()
    if store is not None:
        return default_workspace(store, campaign)
    return (
        _data_dir()
        / "tasks"
        / "campaigns"
        / str(campaign.get("id") or "campaign")
    )


def checkpoint_dir(workspace: str | Path, campaign_id: str) -> Path:
    return Path(workspace) / CAMPAIGN_DIR / campaign_id


def checkpoint_paths(
    workspace: str | Path, campaign_id: str, round_no: int
) -> tuple[Path, Path]:
    directory = checkpoint_dir(workspace, campaign_id)
    return directory / f"checkpoint-{int(round_no)}.json", directory / "checkpoint.md"


def read_checkpoint(
    workspace: str | Path, campaign_id: str, round_no: int
) -> dict[str, Any] | None:
    payload_path, _ = checkpoint_paths(workspace, campaign_id, round_no)
    try:
        return json.loads(payload_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — missing/corrupt both mean "no checkpoint"
        return None


# ── checkpoints (shared contract) ───────────────────────────────────────────


def _inside_workspace(raw: str, workspace_root: Path) -> str | None:
    text = str(raw or "").strip()
    if not text or "\n" in text or len(text) > 500:
        return None
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = workspace_root / candidate
    try:
        real = candidate.resolve()
        rel = real.relative_to(workspace_root)
    except (OSError, ValueError):
        return None
    if not real.exists():
        return None
    return str(rel).replace("\\", "/")


def _validate_checkpoint_native(
    payload: dict[str, Any] | None,
    workspace: str | Path,
    expected_round: int | None = None,
) -> tuple[bool, str]:
    if not isinstance(payload, dict):
        return False, "checkpoint is missing (record one before completing)"
    if expected_round is not None and payload.get("round") != expected_round:
        return False, (
            f"checkpoint round {payload.get('round')!r} does not match round {expected_round}"
        )
    status = payload.get("status")
    if status not in CHECKPOINT_STATUSES:
        return False, f"checkpoint status must be one of {CHECKPOINT_STATUSES}, got {status!r}"
    for key in ("done", "next", "evidence"):
        value = payload.get(key)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            return False, f"checkpoint.{key} must be a list of strings"
    risks = payload.get("risks", [])
    if not isinstance(risks, list) or not all(isinstance(item, str) for item in risks):
        return False, "checkpoint.risks must be a list of strings"
    if not payload["evidence"]:
        return False, "checkpoint.evidence must contain at least one path"
    root = Path(workspace).resolve()
    inside = [_inside_workspace(item, root) for item in payload["evidence"]]
    if not any(inside):
        return False, "no checkpoint evidence entry is an existing path INSIDE the workspace"
    return True, "ok"


def validate_checkpoint(
    payload: dict[str, Any] | None,
    workspace: str | Path,
    expected_round: int | None = None,
) -> tuple[bool, str]:
    """Return ``(ok, why)``; never raises."""
    return _validate_checkpoint_native(payload, workspace, expected_round)


def _write_checkpoint_markdown_native(
    workspace: str | Path, campaign_id: str, payload: dict[str, Any]
) -> Path:
    _, md_path = checkpoint_paths(workspace, campaign_id, int(payload.get("round") or 0))
    md_path.parent.mkdir(parents=True, exist_ok=True)

    def block(items: list[str], empty: str) -> str:
        return "\n".join(f"- {item}" for item in items) if items else f"- {empty}"

    body = "\n".join(
        [
            f"# Campaign checkpoint — {campaign_id} · round {payload.get('round')}",
            "",
            f"**Status:** {payload.get('status')}",
            "",
            "## Done",
            block(list(payload.get("done") or []), "(nothing recorded)"),
            "",
            "## Next",
            block(list(payload.get("next") or []), "(none — objective achieved)"),
            "",
            "## Evidence",
            block(list(payload.get("evidence") or []), "(none)"),
            "",
            "## Risks",
            block(list(payload.get("risks") or []), "(none)"),
            "",
        ]
    )
    md_path.write_text(body, encoding="utf-8")
    return md_path


def write_checkpoint_markdown(
    workspace: str | Path, campaign_id: str, payload: dict[str, Any]
) -> Path:
    """Write the readable ``checkpoint.md``."""
    return _write_checkpoint_markdown_native(workspace, campaign_id, payload)


def require_campaign(store: TasksStore, reference: str) -> dict[str, Any]:
    campaign = store.find_campaign(reference)
    if campaign is None:
        raise CampaignError(f"no campaign matches {reference!r}")
    return campaign


# ── receipts (campaign-layer shape) ─────────────────────────────────────────


def _ledger_hash(ledger: dict[str, Any]) -> str:
    blob = json.dumps(ledger, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _local_result_digest(value: Any) -> str | None:
    if value is None:
        return None
    blob = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _receipt_outcome(outcome: str) -> Any:
    try:
        from navig.contracts.execution_receipt import ReceiptOutcome

        return ReceiptOutcome(outcome)
    except Exception:  # noqa: BLE001
        return None


def build_receipt(
    campaign: dict[str, Any],
    *,
    kind: str,
    outcome: str,
    result: str,
    evidence: list[str] | None = None,
    tokens: int = 0,
    round_no: int | None = None,
    started_at: str | None = None,
    completed_at: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One signed receipt in the Campaign Layer's documented shape.

    ``outcome`` is a ``ReceiptOutcome`` value (succeeded/failed/cancelled/
    timed_out). The signed ``ExecutionReceipt`` is used when core has it; an
    install without it still gets the same fields (minus the signature).
    """
    campaign_id = str(campaign["id"])
    round_value = int(
        round_no if round_no is not None else campaign.get("round") or 0
    )
    completed = completed_at or iso(utcnow())
    evidence_list = list(evidence or [])
    ledger = {
        "campaign": campaign_id,
        "kind": kind,
        "round": round_value,
        "result": result,
        "evidence": evidence_list,
        "tokens": int(tokens),
        "model": campaign.get("model") or "",
    }
    digest = _local_result_digest({"result": result, "evidence": evidence_list})
    ledger_hash = _ledger_hash(ledger)
    extra_meta = {
        "campaign_id": campaign_id,
        "round": round_value,
        "evidence": evidence_list,
        "tokens": int(tokens),
        "model": campaign.get("model") or "",
        "kind": kind,
        "source": "navig-tasks",
        **(metadata or {}),
    }

    outcome_value = _receipt_outcome(outcome)

    try:
        from navig.contracts.execution_receipt import (
            ExecutionReceipt,
            result_digest,
            sign_receipt,
        )

        receipt = ExecutionReceipt.from_mission(
            mission_id=f"campaign:{campaign_id}",
            node_id="local",
            title=f"campaign {campaign_id} {kind}",
            capability="campaign",
            outcome=outcome_value,
            completed_at=completed,
            started_at=started_at,
            artifacts={"result_digest": result_digest({"result": result, "evidence": evidence_list}),
                       "ledger_hash": ledger_hash},
            metadata=extra_meta,
        )
        sign_receipt(receipt)
        data = receipt.to_dict()
    except Exception:  # noqa: BLE001 — a partial core still journals the receipt
        data = {
            "receipt_id": f"rcpt-{uuid.uuid4().hex[:16]}",
            "mission_id": f"campaign:{campaign_id}",
            "node_id": "local",
            "title": f"campaign {campaign_id} {kind}",
            "capability": "campaign",
            "outcome": outcome,
            "completed_at": completed,
            "started_at": started_at,
            "artifacts": {"result_digest": digest, "ledger_hash": ledger_hash},
            "metadata": extra_meta,
        }
    data.setdefault("campaign_id", campaign_id)
    data.setdefault("slug", campaign_id)
    data["kind"] = kind
    data["round"] = round_value
    return data


def _append_receipt(
    store: TasksStore,
    campaign: dict[str, Any],
    *,
    kind: str,
    outcome: str,
    result: str,
    evidence: list[str] | None = None,
    tokens: int = 0,
    round_no: int | None = None,
    metadata: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    fresh = store.get_campaign(campaign["id"]) or campaign
    receipt = build_receipt(
        fresh,
        kind=kind,
        outcome=outcome,
        result=result,
        evidence=evidence,
        tokens=tokens,
        round_no=round_no,
        started_at=str(fresh.get("started_at") or fresh.get("created_at") or ""),
        completed_at=iso(now or utcnow()),
        metadata=metadata,
    )
    journal = list(fresh.get("receipts") or [])
    journal.append(receipt)
    store.update_campaign(fresh["id"], {"receipts": journal})
    return receipt


def receipts(store: TasksStore, reference: str) -> list[dict[str, Any]]:
    """The campaign journal — same shape as ``navig campaign receipts``."""
    campaign = require_campaign(store, reference)
    return list(campaign.get("receipts") or [])


def journal_receipt(
    store: TasksStore,
    reference: str,
    *,
    kind: str,
    outcome: str,
    result: str,
    evidence: list[str] | None = None,
    tokens: int = 0,
    metadata: dict[str, Any] | None = None,
    round_no: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Append one receipt to the campaign journal (the durable write).

    The headless worker records a run here; every lifecycle verb in this module
    does the same through the same private builder, so the journal has one shape.
    """
    campaign = require_campaign(store, reference)
    return _append_receipt(
        store,
        campaign,
        kind=kind,
        outcome=outcome,
        result=result,
        evidence=evidence,
        tokens=tokens,
        round_no=round_no,
        metadata=metadata,
        now=now,
    )


# ── events ──────────────────────────────────────────────────────────────────


def _event(
    store: TasksStore,
    campaign: dict[str, Any],
    kind: str,
    status: str,
    detail: Any,
    *,
    now: datetime | None = None,
) -> None:
    store.add_event(
        kind,
        status,
        detail,
        project_id=campaign.get("project_id"),
        campaign_id=campaign["id"],
        at=iso(now or utcnow()),
    )


# ── progress & budgets ──────────────────────────────────────────────────────


def budget_status(campaign: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Token/time/failure caps and what has been spent so far."""
    moment = now or utcnow()
    budgets = campaign.get("budgets") or {}
    used = campaign.get("used") or {}
    tokens_limit = _as_int(budgets.get("tokens"))
    seconds_limit = _as_int(budgets.get("seconds"))
    failures_limit = _as_int(budgets.get("failures"))
    tokens_used = _as_int(used.get("tokens"))
    failures = _as_int(used.get("failures"))
    started = parse_iso(campaign.get("started_at") or campaign.get("created_at"))
    elapsed = max(0, int((moment - started).total_seconds())) if started else 0

    reason: str | None = None
    if tokens_limit and tokens_used >= tokens_limit:
        reason = "budget-token"
    elif seconds_limit and elapsed >= seconds_limit:
        reason = "budget-time"
    elif failures_limit and failures >= failures_limit:
        reason = "failure-streak"

    return {
        "tokens": {
            "limit": tokens_limit,
            "used": tokens_used,
            "exhausted": bool(tokens_limit and tokens_used >= tokens_limit),
        },
        "time": {
            "limit_seconds": seconds_limit,
            "elapsed_seconds": elapsed,
            "exhausted": bool(seconds_limit and elapsed >= seconds_limit),
        },
        "failures": {
            "limit": failures_limit,
            "used": failures,
            "exhausted": bool(failures_limit and failures >= failures_limit),
        },
        "exhausted": reason is not None,
        "reason": reason,
    }


def campaign_progress(
    store: TasksStore, campaign: dict[str, Any], *, now: datetime | None = None
) -> dict[str, Any]:
    """Tasks done/total overall and per phase; what the review and deck render."""
    tasks = store.campaign_tasks(campaign["id"])
    phases = [str(item) for item in campaign.get("phases") or []] or ["main"]
    current = str(campaign.get("phase") or phases[0])

    def bucket(rows: list[dict[str, Any]]) -> dict[str, int]:
        live = [row for row in rows if row.get("status") != "cancelled"]
        done = sum(1 for row in live if row.get("status") == "done")
        return {
            "total": len(live),
            "done": done,
            "open": sum(1 for row in live if row.get("status") == "open"),
            "snoozed": sum(1 for row in live if row.get("status") == "snoozed"),
            "cancelled": sum(1 for row in rows if row.get("status") == "cancelled"),
            "percent": int(round((done / len(live)) * 100)) if live else 0,
        }

    by_phase: list[dict[str, Any]] = []
    for name in phases:
        rows = [
            row
            for row in tasks
            if (row.get("phase") or phases[0]) == name
        ]
        by_phase.append({"phase": name, **bucket(rows)})

    overall = bucket(tasks)
    current_row = next((row for row in by_phase if row["phase"] == current), by_phase[0])
    last_phase = phases[-1]
    remaining = current_row["total"] - current_row["done"]
    can_advance = (
        campaign.get("state") == "active"
        and current != last_phase
        and remaining <= 0
    )
    blocker: str | None = None
    if campaign.get("state") != "active":
        blocker = f"campaign is {campaign.get('state')}"
    elif current == last_phase:
        blocker = "already at the final phase"
    elif remaining > 0:
        blocker = f"{remaining} task(s) left in {current!r} (or a verifier must pass)"
    return {
        "campaign_id": campaign["id"],
        "state": campaign.get("state"),
        "terminal": campaign.get("terminal"),
        "blocker": campaign.get("blocker"),
        "phase": current,
        "phases": by_phase,
        "overall": overall,
        "remaining": remaining,
        "can_advance": can_advance,
        "can_pause": campaign.get("state") == "active",
        "advance_blocker": blocker,
        "budget": budget_status(campaign, now=now),
    }


def campaign_summary(
    store: TasksStore, campaign: dict[str, Any], *, now: datetime | None = None
) -> dict[str, Any]:
    """The compact row the review card and list command show."""
    progress = campaign_progress(store, campaign, now=now)
    return {
        "id": campaign["id"],
        "project_id": campaign.get("project_id"),
        "title": campaign.get("title"),
        "state": campaign.get("state"),
        "terminal": campaign.get("terminal"),
        "phase": progress["phase"],
        "phases": [row["phase"] for row in progress["phases"]],
        "overall": progress["overall"],
        "current": next(
            (row for row in progress["phases"] if row["phase"] == progress["phase"]),
            progress["phases"][0],
        ),
        "percent": progress["overall"]["percent"],
        "can_advance": progress["can_advance"],
        "can_pause": progress["can_pause"],
        "advance_blocker": progress["advance_blocker"],
        "blocker": campaign.get("blocker"),
        "budget": progress["budget"],
        "round": _as_int(campaign.get("round")),
        "goal": campaign.get("goal") or "",
    }


# ── task attachment ─────────────────────────────────────────────────────────


def attach_tasks(
    store: TasksStore,
    reference: str,
    tasks: Any,
    *,
    phase: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Attach existing tasks (ids or unique prefixes) to the campaign's phase."""
    campaign = require_campaign(store, reference)
    if campaign.get("state") == "done":
        raise CampaignError(f"campaign {campaign['id']!r} is done; it accepts no more tasks")
    target_phase = engine.campaign_phase(campaign, phase)
    attached: list[dict[str, Any]] = []
    for raw in _clean_list(tasks):
        task = store.find_task(raw)
        if task is None:
            raise CampaignError(f"no task matches {raw!r}")
        if task["project_id"] != campaign["project_id"]:
            raise CampaignError(
                f"task {task['id']!r} belongs to project {task['project_id']!r},"
                f" not {campaign['project_id']!r}"
            )
        if task.get("campaign_id") and task["campaign_id"] != campaign["id"]:
            raise CampaignError(
                f"task {task['id']!r} already belongs to campaign {task['campaign_id']!r}"
            )
        updated = engine.update_task(
            store,
            task["id"],
            campaign=campaign["id"],
            phase=target_phase,
            now=now,
        )
        _event(
            store,
            campaign,
            "campaign.task_attached",
            "ok",
            {"task": updated["id"], "title": updated["title"], "phase": updated["phase"]},
            now=now,
        )
        attached.append(updated)
    return attached


def normalise_template(template: Any) -> list[dict[str, Any]]:
    """Template → ``[{title, phase, due?, priority?, notes?}]``.

    Accepted: a list of titles/dicts, or ``{phase: [titles/dicts]}``.
    """
    out: list[dict[str, Any]] = []

    def add(item: Any, default_phase: str | None = None) -> None:
        if isinstance(item, str):
            if item.strip():
                out.append({"title": item.strip(), "phase": default_phase})
            return
        if isinstance(item, dict):
            title = str(item.get("title") or "").strip()
            if not title:
                return
            out.append(
                {
                    "title": title,
                    "phase": str(item.get("phase") or default_phase or "").strip() or None,
                    "due": item.get("due"),
                    "priority": item.get("priority"),
                    "notes": str(item.get("notes") or ""),
                }
            )

    if isinstance(template, dict):
        for phase, items in template.items():
            if isinstance(items, (list, tuple)):
                for item in items:
                    add(item, str(phase))
            else:
                add(items, str(phase))
    elif isinstance(template, (list, tuple)):
        for item in template:
            add(item)
    return out


def _create_template_tasks(
    store: TasksStore,
    campaign: dict[str, Any],
    *,
    now: datetime | None = None,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    fresh = store.get_campaign(campaign["id"]) or campaign
    used = dict(fresh.get("used") or {})
    if used.get("template_created"):
        return []
    template = normalise_template(fresh.get("template"))
    if not template:
        return []
    phases = [str(item) for item in fresh.get("phases") or []] or ["main"]
    created: list[dict[str, Any]] = []
    for item in template:
        phase = item.get("phase") or fresh.get("phase") or phases[0]
        if phase not in phases:
            raise CampaignError(
                f"template phase {phase!r} is not one of {', '.join(phases)}"
            )
        task = engine.add_task(
            store,
            project=str(fresh["project_id"]),
            title=str(item["title"]),
            notes=str(item.get("notes") or ""),
            due=item.get("due"),
            priority=item.get("priority") or "normal",
            source="campaign",
            campaign=fresh["id"],
            phase=phase,
            now=now,
            config=config,
        )
        created.append(task)
    used["template_created"] = True
    store.update_campaign(fresh["id"], {"used": used})
    return created


# ── lifecycle ───────────────────────────────────────────────────────────────


def create_campaign(
    store: TasksStore,
    *,
    project: str,
    title: str,
    goal: str = "",
    phases: Any = None,
    budgets: dict[str, Any] | None = None,
    tokens: Any = 0,
    seconds: Any = 0,
    failures: Any = 0,
    hours: Any = None,
    verify: str | None = None,
    template: Any = None,
    tasks: Any = None,
    campaign_id: str | None = None,
    workspace: str | Path | None = None,
    start: bool = False,
    now: datetime | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a campaign row (planned), optionally starting it immediately."""
    moment = now or utcnow()
    clean_title = str(title or "").strip()
    if not clean_title:
        raise CampaignError("a campaign needs a title")
    project_row = engine.ensure_project(store, project, config=config)
    phase_list = _normalise_phases(phases)
    base_id = _slug(campaign_id or clean_title)
    cid = base_id
    suffix = 2
    while store.get_campaign(cid) is not None:
        stem = base_id[: max(1, 48 - len(str(suffix)) - 1)]
        cid = f"{stem}-{suffix}"[:48]
        suffix += 1

    project_entry = C.projects(config).get(project_row["id"]) or {}
    ws = workspace or project_entry.get("space") or None
    row = {
        "id": cid,
        "project_id": project_row["id"],
        "title": clean_title,
        "goal": str(goal or "").strip(),
        "phases": phase_list,
        "phase": phase_list[0],
        "state": "planned",
        "budgets": _normalise_budgets(
            budgets, tokens=tokens, seconds=seconds, failures=failures, hours=hours
        ),
        "used": {"tokens": 0, "failures": 0},
        "terminal": None,
        "blocker": None,
        "checkpoint": {},
        "receipts": [],
        "template": normalise_template(template),
        "verify": str(verify or "").strip() or None,
        "workspace": str(Path(ws).expanduser()) if ws else None,
        "round": 0,
        "started_at": None,
        "created_at": iso(moment),
        "updated_at": iso(moment),
    }
    if row["workspace"] is None:
        row["workspace"] = str(default_workspace(store, row))
    store.save_campaign(row)
    _event(
        store,
        row,
        "campaign.created",
        "ok",
        {"title": clean_title, "goal": row["goal"], "phases": phase_list},
        now=moment,
    )

    if start or tasks or template:
        started = start_campaign(
            store,
            cid,
            tasks=tasks,
            template=template,
            now=moment,
            config=config,
            activate=start,
        )
        row = started["campaign"]
        row["_start"] = {
            "created_tasks": [task["id"] for task in started["created_tasks"]],
            "attached_tasks": [task["id"] for task in started["attached_tasks"]],
        }
    final = store.get_campaign(cid) or row
    if row.get("_start"):
        final["_start"] = row["_start"]
    return final


def start_campaign(
    store: TasksStore,
    reference: str,
    *,
    tasks: Any = None,
    template: Any = None,
    phase: str | None = None,
    now: datetime | None = None,
    config: dict[str, Any] | None = None,
    activate: bool = True,
) -> dict[str, Any]:
    """Arm the campaign: active, optionally materialise/attach tasks."""
    moment = now or utcnow()
    campaign = require_campaign(store, reference)
    if campaign.get("state") == "done":
        raise CampaignError(f"campaign {campaign['id']!r} is done")
    if campaign.get("state") == "blocked":
        raise CampaignError(
            f"campaign {campaign['id']!r} is blocked ({campaign.get('blocker')});"
            " clear it with campaigns resume --force"
        )
    values: dict[str, Any] = {}
    if template is not None:
        values["template"] = normalise_template(template)
    if activate and campaign.get("state") == "planned":
        values.update(state="active", started_at=campaign.get("started_at") or iso(moment))
    if values:
        store.update_campaign(campaign["id"], values)
    fresh = store.get_campaign(campaign["id"]) or campaign

    created = _create_template_tasks(store, fresh, now=moment, config=config)
    attached = attach_tasks(store, fresh["id"], tasks, phase=phase, now=moment) if tasks else []
    fresh = store.get_campaign(campaign["id"]) or fresh
    if activate and fresh.get("state") == "planned":
        store.update_campaign(fresh["id"], {"state": "active", "started_at": iso(moment)})
        fresh = store.get_campaign(campaign["id"]) or fresh
    _event(
        store,
        fresh,
        "campaign.started",
        "ok",
        {
            "state": fresh.get("state"),
            "created_tasks": [task["id"] for task in created],
            "attached_tasks": [task["id"] for task in attached],
        },
        now=moment,
    )
    _append_receipt(
        store,
        fresh,
        kind="start",
        outcome="succeeded",
        result=f"campaign {fresh['id']} {fresh.get('state')}",
        evidence=[],
        metadata={"created_tasks": len(created), "attached_tasks": len(attached)},
        now=moment,
    )
    return {
        "campaign": store.get_campaign(campaign["id"]) or fresh,
        "created_tasks": created,
        "attached_tasks": attached,
    }


def pause_campaign(
    store: TasksStore, reference: str, *, now: datetime | None = None
) -> dict[str, Any]:
    moment = now or utcnow()
    campaign = require_campaign(store, reference)
    if campaign.get("state") == "paused":
        return campaign
    if campaign.get("state") in TERMINAL_STATES:
        raise CampaignError(f"campaign {campaign['id']!r} is {campaign['state']}")
    store.update_campaign(campaign["id"], {"state": "paused"})
    fresh = store.get_campaign(campaign["id"]) or campaign
    _event(store, fresh, "campaign.paused", "ok", {"from": campaign.get("state")}, now=moment)
    _append_receipt(
        store,
        fresh,
        kind="pause",
        outcome="succeeded",
        result=f"campaign {fresh['id']} paused",
        now=moment,
    )
    return fresh


def rearm_tasks(
    store: TasksStore, campaign: dict[str, Any], *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Re-open campaign tasks whose snooze elapsed; event every due one.

    This is the resume-from-checkpoint helper: after a restart the durable row
    and checkpoint are authoritative, and the tasks that the clock has reached
    are handed back to the review queue (never duplicated).
    """
    moment = now or utcnow()
    rearmed: list[dict[str, Any]] = []
    for task in store.campaign_tasks(campaign["id"], limit=5000):
        if task.get("status") == "snoozed":
            until = parse_iso(task.get("snooze_until"))
            if until is None or until > moment:
                continue
            task.update(status="open", snooze_until=None)
            store.save_task(task)
            _event(
                store,
                campaign,
                "campaign.task_rearmed",
                "ok",
                {"task": task["id"], "title": task["title"], "phase": task.get("phase")},
                now=moment,
            )
            rearmed.append(task)
        elif task.get("status") == "open":
            due = parse_iso(task.get("due_at"))
            if due is not None and due <= moment:
                _event(
                    store,
                    campaign,
                    "campaign.task_due",
                    "ok",
                    {"task": task["id"], "title": task["title"], "due_at": task.get("due_at")},
                    now=moment,
                )
                rearmed.append(task)
    return rearmed


def resume_campaign(
    store: TasksStore,
    reference: str,
    *,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Resume a paused (or, with ``force``, checkpoint-blocked) campaign."""
    moment = now or utcnow()
    campaign = require_campaign(store, reference)
    state = campaign.get("state")
    if state == "done":
        raise CampaignError(f"campaign {campaign['id']!r} is done")
    if state == "blocked":
        if not force:
            raise CampaignError(
                f"campaign {campaign['id']!r} is blocked ({campaign.get('blocker')});"
                " pass --force after fixing it"
            )
        budget = budget_status(campaign, now=moment)
        if budget["exhausted"]:
            raise CampaignError(
                f"budget is still exhausted ({budget['reason']}); raise the campaign"
                " budgets before resuming"
            )
    if state not in ("paused", "blocked", "planned", "active"):
        raise CampaignError(f"campaign {campaign['id']!r} is {state}")
    values: dict[str, Any] = {"state": "active", "terminal": None, "blocker": None}
    if not campaign.get("started_at"):
        values["started_at"] = iso(moment)
    store.update_campaign(campaign["id"], values)
    fresh = store.get_campaign(campaign["id"]) or campaign
    rearmed = rearm_tasks(store, fresh, now=moment)
    checkpoint = fresh.get("checkpoint") or {}
    _event(
        store,
        fresh,
        "campaign.resumed",
        "ok",
        {
            "from": state,
            "rearmed": len(rearmed),
            "checkpoint_round": checkpoint.get("round"),
        },
        now=moment,
    )
    _append_receipt(
        store,
        fresh,
        kind="resume",
        outcome="succeeded",
        result=f"campaign {fresh['id']} resumed from round {checkpoint.get('round') or 0}",
        now=moment,
        metadata={"rearmed": len(rearmed), "from_state": state},
    )
    return {
        "campaign": store.get_campaign(campaign["id"]) or fresh,
        "rearmed": rearmed,
        "checkpoint": checkpoint,
    }


#: Compatibility name for the campaign-layer "resume from checkpoint" concept.
resume_from_checkpoint = resume_campaign


def record_checkpoint(
    store: TasksStore,
    reference: str,
    *,
    status: str = "in_progress",
    done: Any = None,
    next: Any = None,
    evidence: Any = None,
    risks: Any = None,
    round_no: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record the campaign's checkpoint (DB row + JSON/MD files) and journal it."""
    moment = now or utcnow()
    campaign = require_campaign(store, reference)
    if campaign.get("state") == "done":
        raise CampaignError(f"campaign {campaign['id']!r} is done; no more checkpoints")
    if status not in CHECKPOINT_STATUSES:
        raise CampaignError(
            f"checkpoint status must be one of {', '.join(CHECKPOINT_STATUSES)}"
        )
    round_value = int(round_no if round_no is not None else _as_int(campaign.get("round")) + 1)
    if round_value < 1:
        round_value = 1
    workspace = campaign_workspace(campaign, store=store)
    workspace.mkdir(parents=True, exist_ok=True)
    json_path, _ = checkpoint_paths(workspace, campaign["id"], round_value)
    json_path.parent.mkdir(parents=True, exist_ok=True)

    payload: dict[str, Any] = {
        "round": round_value,
        "status": status,
        "done": _clean_list(done),
        "next": _clean_list(next),
        "evidence": _clean_list(evidence),
        "risks": _clean_list(risks),
        "phase": campaign.get("phase"),
    }
    if not payload["evidence"]:
        payload["evidence"] = [
            str(json_path.relative_to(workspace)).replace("\\", "/")
        ]
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    ok, why = validate_checkpoint(payload, workspace, round_value)
    if not ok:
        try:
            json_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise CampaignError(f"checkpoint refused: {why}")
    md_path = write_checkpoint_markdown(workspace, campaign["id"], payload)

    values: dict[str, Any] = {"checkpoint": payload, "round": round_value}
    if status == "blocked":
        blocker = (
            payload["risks"][0]
            if payload["risks"]
            else (payload["next"][0] if payload["next"] else "agent checked in blocked")
        )
        values.update(state="blocked", terminal="blocked", blocker=blocker)
    store.update_campaign(campaign["id"], values)
    fresh = store.get_campaign(campaign["id"]) or campaign
    _event(
        store,
        fresh,
        "campaign.checkpoint",
        status,
        {
            "round": round_value,
            "status": status,
            "done": payload["done"],
            "next": payload["next"],
            "evidence": payload["evidence"],
        },
        now=moment,
    )
    receipt = _append_receipt(
        store,
        fresh,
        kind="checkpoint",
        outcome="cancelled" if status == "blocked" else "succeeded",
        result=f"checkpoint round {round_value} ({status})",
        evidence=payload["evidence"],
        round_no=round_value,
        metadata={"phase": campaign.get("phase")},
        now=moment,
    )
    return {
        "campaign": store.get_campaign(campaign["id"]) or fresh,
        "checkpoint": payload,
        "paths": {"json": str(json_path), "markdown": str(md_path)},
        "receipt": receipt,
    }


#: The campaign-layer contract name, kept as an alias.
record_goal_checkpoint = record_checkpoint


# ── verifier ────────────────────────────────────────────────────────────────


def _native_run_verifier(
    command: str, cwd: str | Path, timeout_seconds: int
) -> dict[str, Any]:
    try:
        proc = subprocess.run(  # noqa: S602 — the operator authored this command on purpose
            command,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            # The verifier's own output is opaque (a test runner, a build): decode it as
            # UTF-8 and keep what came back rather than failing on the console code page.
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "exit_code": None,
            "timed_out": True,
            "output_tail": f"verifier timed out after {timeout_seconds}s",
        }
    except (OSError, ValueError) as exc:
        return {"ok": False, "exit_code": None, "timed_out": False, "output_tail": str(exc)}
    output = ((proc.stderr or "") + (proc.stdout or "")).strip()
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "timed_out": False,
        "output_tail": output[-2000:],
    }


def _normalise_verify_result(
    raw: Any, command: str, cwd: str | Path, timeout_seconds: int
) -> dict[str, Any]:
    if isinstance(raw, dict):
        exit_code = raw.get("exit_code")
        ok = raw.get("ok")
        if ok is None:
            ok = exit_code == 0
        return {
            "ok": bool(ok),
            "exit_code": exit_code,
            "timed_out": bool(raw.get("timed_out")),
            "output_tail": str(
                raw.get("output_tail") or raw.get("output") or raw.get("error") or ""
            )[-2000:],
            "command": command,
            "cwd": str(cwd),
        }
    return {
        "ok": bool(raw),
        "exit_code": 0 if raw else 1,
        "timed_out": False,
        "output_tail": "",
        "command": command,
        "cwd": str(cwd),
    }


def run_verifier(
    command: str,
    cwd: str | Path,
    timeout_seconds: int = DEFAULT_VERIFY_TIMEOUT_SECONDS,
    *,
    runner: Any = None,
) -> dict[str, Any]:
    """Run the shell proof with a timeout; exit 0 is the only success.

    Precedence: an injected ``runner`` (tests), then the native subprocess runner.
    """
    if runner is not None:
        raw = runner({"command": command, "cwd": str(cwd), "timeout": timeout_seconds})
        if inspect.isawaitable(raw):
            raw = asyncio.run(raw)
        return _normalise_verify_result(raw, command, cwd, timeout_seconds)
    result = _native_run_verifier(command, cwd, timeout_seconds)
    result.update({"command": command, "cwd": str(cwd), "via": "native"})
    return result


def verify_campaign(
    store: TasksStore,
    reference: str,
    *,
    command: str | None = None,
    runner: Any = None,
    timeout_seconds: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run the campaign verifier and journal the result (ok or not)."""
    moment = now or utcnow()
    campaign = require_campaign(store, reference)
    proof = str(command or campaign.get("verify") or "").strip()
    if not proof:
        raise CampaignError(
            "no verifier — pass --command or set one when creating the campaign"
        )
    timeout = int(timeout_seconds or DEFAULT_VERIFY_TIMEOUT_SECONDS)
    workspace = campaign_workspace(campaign, store=store)
    workspace.mkdir(parents=True, exist_ok=True)
    result = run_verifier(proof, workspace, timeout, runner=runner)
    outcome = "timed_out" if result.get("timed_out") else (
        "succeeded" if result.get("ok") else "failed"
    )
    _event(
        store,
        campaign,
        "campaign.verified",
        "ok" if result.get("ok") else "failed",
        {
            "command": proof,
            "exit_code": result.get("exit_code"),
            "timed_out": result.get("timed_out"),
            "output_tail": result.get("output_tail") or "",
        },
        now=moment,
    )
    receipt = _append_receipt(
        store,
        campaign,
        kind="verify",
        outcome=outcome,
        result=f"verifier {'passed' if result.get('ok') else 'refused'}: {proof}",
        evidence=[str(workspace)] if result.get("ok") else [],
        metadata={"command": proof, "exit_code": result.get("exit_code")},
        now=moment,
    )
    return {
        "campaign": store.get_campaign(campaign["id"]) or campaign,
        "verify": result,
        "receipt": receipt,
    }


# ── advance / complete ──────────────────────────────────────────────────────


def _remaining_text(progress: dict[str, Any]) -> str:
    return (
        f"{progress['remaining']} task(s) left in phase {progress['phase']!r}"
    )


def advance_campaign(
    store: TasksStore,
    reference: str,
    *,
    command: str | None = None,
    runner: Any = None,
    timeout_seconds: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Move to the next phase: previous tasks done, or the verifier exits 0."""
    moment = now or utcnow()
    campaign = require_campaign(store, reference)
    if campaign.get("state") == "planned":
        # `advance` is the one lifecycle verb that reads naturally as "go":
        # arm a planned campaign first, then apply the phase gate.
        store.update_campaign(
            campaign["id"],
            {"state": "active", "started_at": campaign.get("started_at") or iso(moment)},
        )
        campaign = store.get_campaign(campaign["id"]) or campaign
        _event(
            store,
            campaign,
            "campaign.started",
            "ok",
            {"from": "planned", "via": "advance"},
            now=moment,
        )
    if campaign.get("state") != "active":
        raise CampaignError(
            f"campaign {campaign['id']!r} is {campaign.get('state')}; resume/start it first"
        )
    phases = [str(item) for item in campaign.get("phases") or []] or ["main"]
    current = str(campaign.get("phase") or phases[0])
    progress = campaign_progress(store, campaign, now=moment)
    if progress["remaining"] > 0:
        proof = str(command or campaign.get("verify") or "").strip()
        if not proof:
            raise CampaignError(
                f"{_remaining_text(progress)} — finish them or set a verifier"
            )
        verified = verify_campaign(
            store,
            campaign["id"],
            command=proof,
            runner=runner,
            timeout_seconds=timeout_seconds,
            now=moment,
        )
        if not verified["verify"].get("ok"):
            _event(
                store,
                campaign,
                "campaign.advance_blocked",
                "failed",
                {
                    "phase": current,
                    "reason": "verifier failed",
                    "exit_code": verified["verify"].get("exit_code"),
                },
                now=moment,
            )
            tail = str(verified["verify"].get("output_tail") or "").strip()
            raise CampaignError(
                "verifier refused the advance"
                + (f": {tail[-800:]}" if tail else "")
            )
        campaign = store.get_campaign(campaign["id"]) or campaign
    index = phases.index(current) if current in phases else 0
    if index + 1 >= len(phases):
        raise CampaignError(
            f"campaign {campaign['id']!r} is on its final phase {current!r};"
            " use campaigns done"
        )
    next_phase = phases[index + 1]
    store.update_campaign(campaign["id"], {"phase": next_phase})
    fresh = store.get_campaign(campaign["id"]) or campaign
    checkpoint = record_checkpoint(
        store,
        fresh["id"],
        status="in_progress",
        done=[f"phase {current} complete"],
        next=[f"phase {next_phase}"],
        now=moment,
    )
    fresh = store.get_campaign(campaign["id"]) or fresh
    _event(
        store,
        fresh,
        "campaign.phase_advanced",
        "ok",
        {"from": current, "to": next_phase, "task_progress": progress["overall"]},
        now=moment,
    )
    receipt = _append_receipt(
        store,
        fresh,
        kind="advance",
        outcome="succeeded",
        result=f"phase {current} → {next_phase}",
        evidence=checkpoint["checkpoint"]["evidence"],
        metadata={"from": current, "to": next_phase},
        now=moment,
    )
    return {
        "campaign": store.get_campaign(campaign["id"]) or fresh,
        "from": current,
        "to": next_phase,
        "progress": campaign_progress(store, fresh, now=moment),
        "checkpoint": checkpoint["checkpoint"],
        "receipt": receipt,
    }


def complete_campaign(
    store: TasksStore,
    reference: str,
    *,
    command: str | None = None,
    runner: Any = None,
    timeout_seconds: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Finish the campaign: every live task done (or verifier 0) and a checkpoint."""
    moment = now or utcnow()
    campaign = require_campaign(store, reference)
    if campaign.get("state") == "done":
        return campaign
    if campaign.get("state") in ("paused", "planned"):
        raise CampaignError(
            f"campaign {campaign['id']!r} is {campaign.get('state')}; resume/start it first"
        )
    if campaign.get("state") == "blocked" and campaign.get("terminal") == "budget":
        raise CampaignError(
            f"campaign {campaign['id']!r} is blocked on budget"
            f" ({campaign.get('blocker')}); raise the budgets or resume --force"
        )
    progress = campaign_progress(store, campaign, now=moment)
    overall = progress["overall"]
    proof = str(command or campaign.get("verify") or "").strip()
    if proof:
        # R4: before ANY completion is accepted the operator's proof must exit 0,
        # even when every task already looks done.
        verified = verify_campaign(
            store,
            campaign["id"],
            command=proof,
            runner=runner,
            timeout_seconds=timeout_seconds,
            now=moment,
        )
        if not verified["verify"].get("ok"):
            _event(
                store,
                campaign,
                "campaign.done_blocked",
                "failed",
                {"reason": "verifier failed", "exit_code": verified["verify"].get("exit_code")},
                now=moment,
            )
            tail = str(verified["verify"].get("output_tail") or "").strip()
            raise CampaignError(
                "verifier refused completion" + (f": {tail[-800:]}" if tail else "")
            )
        campaign = store.get_campaign(campaign["id"]) or campaign
    elif overall["total"] > 0 and overall["done"] < overall["total"]:
        raise CampaignError(
            f"{overall['total'] - overall['done']} task(s) are still open —"
            " finish them or set a verifier"
        )

    checkpoint = campaign.get("checkpoint") or {}
    if not checkpoint:
        _event(
            store,
            campaign,
            "campaign.done_blocked",
            "blocked",
            {"reason": "no-checkpoint", "phase": campaign.get("phase")},
            now=moment,
        )
        raise CampaignError(
            f"campaign {campaign['id']!r} has no checkpoint — record one with"
            " navig tasks campaigns checkpoint (no-checkpoint blocker)"
        )
    if checkpoint.get("status") == "blocked":
        raise CampaignError(
            f"campaign {campaign['id']!r} is blocked by its checkpoint:"
            f" {campaign.get('blocker') or 'agent checked in blocked'}"
        )

    store.update_campaign(
        campaign["id"], {"state": "done", "terminal": "done", "blocker": None}
    )
    fresh = store.get_campaign(campaign["id"]) or campaign
    _event(
        store,
        fresh,
        "campaign.done",
        "ok",
        {"phase": fresh.get("phase"), "progress": overall, "round": checkpoint.get("round")},
        now=moment,
    )
    receipt = _append_receipt(
        store,
        fresh,
        kind="done",
        outcome="succeeded",
        result=f"campaign {fresh['id']} done",
        evidence=list(checkpoint.get("evidence") or []),
        round_no=_as_int(checkpoint.get("round")),
        metadata={"phase": fresh.get("phase")},
        now=moment,
    )
    return {
        "campaign": store.get_campaign(campaign["id"]) or fresh,
        "progress": campaign_progress(store, fresh, now=moment),
        "checkpoint": checkpoint,
        "receipt": receipt,
    }


# ── budget enforcement on agent_run ─────────────────────────────────────────


def _budget_refusal(
    campaign: dict[str, Any], reason: str, *, action: str = "agent_run"
) -> dict[str, Any]:
    detail = {
        "budget-token": "the token budget is exhausted",
        "budget-time": "the wall-clock budget is exhausted",
        "failure-streak": "the consecutive-failure budget is exhausted",
    }.get(reason, "a budget is exhausted")
    return {
        "ok": False,
        "status": "campaign_budget",
        "blocker": reason,
        "detail": (
            f"campaign {campaign['id']!r} cannot run {action}: {detail}"
            " — raise the budget or resume the campaign"
        ),
        "campaign": campaign,
    }


def enforce_agent_budget(
    store: TasksStore,
    reference: str | None,
    *,
    action: str = "agent_run",
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Refuse an agent run when the campaign's budget is exhausted.

    Before refusing, the current state is checkpointed (status ``blocked``) and
    the campaign moves to ``blocked`` with the ``budget`` terminal reason — so
    the journal shows *why* it stopped, not just that a run failed.
    """
    if not reference:
        return None
    campaign = store.find_campaign(str(reference))
    if campaign is None:
        return None
    if campaign.get("state") == "blocked" and campaign.get("terminal") == "budget":
        checkpoint = campaign.get("checkpoint") or {}
        if not checkpoint or checkpoint.get("status") != "blocked":
            try:
                record_checkpoint(
                    store,
                    campaign["id"],
                    status="blocked",
                    next=[f"{action} refused: budget exhausted"],
                    risks=[f"{campaign.get('blocker') or 'budget'} exhausted before {action}"],
                    now=now,
                )
                store.update_campaign(
                    campaign["id"],
                    {
                        "state": "blocked",
                        "terminal": "budget",
                        "blocker": campaign.get("blocker"),
                    },
                )
            except Exception:  # noqa: BLE001 — the refusal still returns
                pass
            campaign = store.get_campaign(campaign["id"]) or campaign
        _event(
            store,
            campaign,
            "campaign.budget_refused",
            "blocked",
            {"reason": campaign.get("blocker") or "budget", "action": action},
            now=now,
        )
        return _budget_refusal(
            campaign, str(campaign.get("blocker") or "budget"), action=action
        )
    if campaign.get("state") in ("done",) or campaign.get("state") == "paused":
        return None
    status = budget_status(campaign, now=now)
    if not status["exhausted"]:
        return None
    reason = str(status["reason"])
    try:
        record_checkpoint(
            store,
            campaign["id"],
            status="blocked",
            done=[],
            next=[f"{action} refused: {reason}"],
            risks=[f"{reason}: campaign budget exhausted before {action}"],
            now=now,
        )
    except Exception as exc:  # noqa: BLE001 — the refusal must still happen
        _event(
            store,
            campaign,
            "campaign.budget_refused",
            "failed",
            {"reason": reason, "action": action, "checkpoint_error": str(exc)},
            now=now,
        )
    store.update_campaign(
        campaign["id"],
        {"state": "blocked", "terminal": "budget", "blocker": reason},
    )
    fresh = store.get_campaign(campaign["id"]) or campaign
    _event(
        store,
        fresh,
        "campaign.budget_refused",
        "blocked",
        {
            "reason": reason,
            "action": action,
            "tokens": status["tokens"],
            "time": status["time"],
            "failures": status["failures"],
        },
        now=now,
    )
    _append_receipt(
        store,
        fresh,
        kind="budget_refusal",
        outcome="cancelled",
        result=f"{action} refused: {reason}",
        now=now,
        metadata={"reason": reason, "action": action},
    )
    return _budget_refusal(store.get_campaign(campaign["id"]) or fresh, reason, action=action)


def record_usage(
    store: TasksStore,
    reference: str | None,
    *,
    tokens: int = 0,
    failure: bool = False,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Account one agent run against the campaign (token spend + failure streak)."""
    if not reference:
        return None
    campaign = store.find_campaign(str(reference))
    if campaign is None:
        return None
    used = dict(campaign.get("used") or {})
    used["tokens"] = _as_int(used.get("tokens")) + max(0, int(tokens or 0))
    used["failures"] = _as_int(used.get("failures")) + 1 if failure else 0
    store.update_campaign(campaign["id"], {"used": used})
    fresh = store.get_campaign(campaign["id"]) or campaign
    _event(
        store,
        fresh,
        "campaign.usage",
        "ok" if not failure else "failed",
        {"tokens": int(tokens or 0), "failure": bool(failure)},
        now=now,
    )
    status = budget_status(fresh, now=now)
    if status["exhausted"] and fresh.get("state") == "active":
        store.update_campaign(
            campaign["id"],
            {"state": "blocked", "terminal": "budget", "blocker": status["reason"]},
        )
        fresh = store.get_campaign(campaign["id"]) or fresh
        try:
            record_checkpoint(
                store,
                fresh["id"],
                status="blocked",
                next=[f"budget exhausted: {status['reason']}"],
                risks=[f"{status['reason']} reached while accounting an agent run"],
                now=now,
            )
            store.update_campaign(
                campaign["id"],
                {
                    "state": "blocked",
                    "terminal": "budget",
                    "blocker": status["reason"],
                },
            )
        except Exception:  # noqa: BLE001 — accounting must not fail a run
            pass
        fresh = store.get_campaign(campaign["id"]) or fresh
        _event(
            store,
            fresh,
            "campaign.budget_exhausted",
            "blocked",
            {"reason": status["reason"], "tokens": status["tokens"], "time": status["time"]},
            now=now,
        )
    return store.get_campaign(campaign["id"]) or fresh


# ── show / list ─────────────────────────────────────────────────────────────


def list_campaigns(
    store: TasksStore,
    *,
    project: str | None = None,
    state: Any = None,
    limit: int = 200,
    now: datetime | None = None,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    project_id = engine.ensure_project(store, project, config=config)["id"] if project else None
    rows = store.list_campaigns(project_id=project_id, state=state, limit=limit)
    return [campaign_summary(store, row, now=now) for row in rows]


def show_campaign(
    store: TasksStore,
    reference: str,
    *,
    now: datetime | None = None,
    event_limit: int = 30,
) -> dict[str, Any]:
    campaign = require_campaign(store, reference)
    progress = campaign_progress(store, campaign, now=now)
    checkpoint = campaign.get("checkpoint") or {}
    workspace = campaign_workspace(campaign, store=store)
    return {
        "campaign": campaign,
        "progress": progress,
        "summary": campaign_summary(store, campaign, now=now),
        "tasks": store.campaign_tasks(campaign["id"], limit=5000),
        "checkpoint": checkpoint,
        "receipts": list(campaign.get("receipts") or []),
        "events": store.list_events(campaign_id=campaign["id"], limit=event_limit),
        "workspace": str(workspace),
        "checkpoint_path": (
            str(checkpoint_paths(workspace, campaign["id"], _as_int(checkpoint.get("round")))[0])
            if checkpoint
            else None
        ),
    }


__all__ = [
    "CAMPAIGN_DIR",
    "CAMPAIGN_STATES",
    "CHECKPOINT_STATUSES",
    "CampaignError",
    "DEFAULT_VERIFY_TIMEOUT_SECONDS",
    "TERMINAL_REASONS",
    "TERMINAL_STATES",
    "advance_campaign",
    "attach_tasks",
    "budget_status",
    "build_receipt",
    "campaign_progress",
    "campaign_summary",
    "campaign_workspace",
    "checkpoint_dir",
    "checkpoint_paths",
    "complete_campaign",
    "create_campaign",
    "enforce_agent_budget",
    "journal_receipt",
    "list_campaigns",
    "normalise_template",
    "pause_campaign",
    "read_checkpoint",
    "rearm_tasks",
    "receipts",
    "record_checkpoint",
    "record_goal_checkpoint",
    "record_usage",
    "require_campaign",
    "resume_campaign",
    "resume_from_checkpoint",
    "run_verifier",
    "show_campaign",
    "start_campaign",
    "validate_checkpoint",
    "verify_campaign",
    "write_checkpoint_markdown",
]
