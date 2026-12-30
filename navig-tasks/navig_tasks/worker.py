"""The headless campaign worker — one budgeted action per invocation.

This is the missions-daemon lane for campaigns stored in ``tasks.db`` (the
campaign-layer branch's ``navig.daemon.campaign_worker`` writes a different
store, which this plugin deliberately never opens):

1. **Claim one campaign.** ``navig tasks worker`` takes an atomic SQLite lease
   (``TasksStore.claim_lease``) before it reads anything it might act on, so two
   cron processes cannot work the same campaign at once. The lease is released
   when the invocation ends; if the process dies, the lease expires and the next
   pass picks the campaign up. Nothing is duplicated.
2. **Pick one task.** The next ``open`` task in the campaign's *current* phase,
   oldest due first (the store's order). A task that was already attempted inside
   ``automations.campaigns.retry_after_seconds`` is skipped with its own lease,
   so a 5-minute cron cannot spend the whole token budget on one task.
3. **Run exactly one ``agent_run``.** The action goes through
   :func:`navig_tasks.actions.execute_action`, so the existing campaign budget
   gate refuses *before* the process spawns and checkpoints the refusal first.
   Usage is recorded by that same gate.
4. **Journal it.** A checkpoint (round, evidence, what remains) and a receipt,
   both in the campaign-layer shape, plus redacted events.
5. **Advance only when the gate allows.** ``campaign_progress()["can_advance"]``
   is the one gate — every live task in the phase done, and not the final phase.

Safety posture, in order of importance:

* **Opt-in.** The worker refuses to run anything unless
  ``automations.campaigns.auto_run`` is true (default false). A dry run is
  allowed without the opt-in because it claims, spawns, checkpoints nothing.
* **One kind only.** The campaign lane executes ``agent_run`` and nothing else.
  Email drafts, HTTP and shell keep their approval cards; the worker cannot
  create, approve or bypass one, and it never calls
  :func:`navig_tasks.actions.approve`.
* **Honest stops.** A paused, planned, done or blocked campaign is skipped with
  the reason; an exhausted budget is refused with the engine's own checkpoint.
  A failed agent run increments the failure streak and blocks the campaign at
  the configured cap — the worker reports that, it does not retry past it.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
from datetime import datetime, timedelta
from typing import Any

from . import actions as A
from . import campaign as CAM
from . import config as C
from . import engine
from .store import TasksStore
from .timeutil import iso, parse_iso, utcnow

#: One running worker per campaign. Released at the end of the invocation.
LEASE_KEY = "campaign-worker:lease:{campaign}"
#: One attempt per task per ``retry_after_seconds`` window (a lease, not a claim).
ATTEMPT_KEY = "campaign-worker:task:{campaign}:{task}"

#: The outcome the CLI and tests read.
STATUSES = ("disabled", "idle", "skipped", "planned", "refused", "ran", "advanced")

#: The exact config key an operator must set — printed, never guessed.
OPT_IN_KEY = "automations.campaigns.auto_run"


class WorkerError(RuntimeError):
    """A refusal the operator can act on (unknown campaign, bad config)."""


# ── async/sync bridge ───────────────────────────────────────────────────────


def _run(coro: Any) -> Any:
    """Run one coroutine from sync code, or from a thread when a loop is live."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(asyncio.run, coro).result(timeout=3600)
    finally:
        pool.shutdown(wait=False)


# ── events ──────────────────────────────────────────────────────────────────


def _event(
    store: TasksStore,
    kind: str,
    status: str,
    detail: dict[str, Any],
    *,
    campaign: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> None:
    store.add_event(
        kind,
        status,
        detail,
        project_id=(campaign or {}).get("project_id"),
        campaign_id=(campaign or {}).get("id"),
        at=iso(now or utcnow()),
    )


# ── state gates ─────────────────────────────────────────────────────────────


def _state_skip(campaign: dict[str, Any]) -> str | None:
    """Why this campaign cannot be worked right now (``None`` = it can).

    Budget exhaustion is deliberately *not* handled here: it has its own
    engine-owned refusal with a checkpoint, so the caller asks
    :func:`campaign.enforce_agent_budget` for it.
    """
    state = str(campaign.get("state") or "")
    if state == "done":
        return "campaign is done"
    if state == "paused":
        return "campaign is paused — resume it to let the worker in"
    if state == "blocked":
        reason = campaign.get("blocker") or campaign.get("terminal") or "no reason recorded"
        return f"campaign is blocked ({reason})"
    if state == "planned":
        return "campaign is planned — start it first (campaigns advance, or resume)"
    if state != "active":
        return f"campaign is {state or 'unknown'}"
    return None


def _lease_key(campaign_id: str) -> str:
    return LEASE_KEY.format(campaign=campaign_id)


def _attempt_key(campaign_id: str, task_id: str) -> str:
    return ATTEMPT_KEY.format(campaign=campaign_id, task=task_id)


def _claim_lease(
    store: TasksStore,
    key: str,
    moment: datetime,
    ttl_seconds: int,
    meta: dict[str, Any] | None = None,
) -> bool:
    return store.claim_lease(
        key,
        iso(moment),
        iso(moment - timedelta(seconds=max(1, int(ttl_seconds)))),
        meta,
    )


def _attempt_free(
    store: TasksStore, key: str, moment: datetime, retry_seconds: int
) -> bool:
    """True when the task has no attempt lease inside the retry window."""
    row = store.get_claim(key)
    if row is None:
        return True
    claimed = parse_iso(row.get("claimed_at"))
    if claimed is None:
        return True
    return claimed <= moment - timedelta(seconds=max(1, int(retry_seconds)))


# ── task selection ──────────────────────────────────────────────────────────


def _next_task(
    store: TasksStore,
    campaign: dict[str, Any],
    *,
    moment: datetime,
    settings: dict[str, Any],
    dry_run: bool,
) -> tuple[dict[str, Any] | None, str]:
    """The next open task in the current phase, plus the reason when there is none.

    A task becomes eligible again after ``retry_after_seconds``; the attempt
    leases are what make a 5-minute cron rotate through the phase instead of
    re-running one task until the budget is gone.
    """
    phase = engine.campaign_phase(campaign)
    rows = store.list_tasks(
        campaign_id=campaign["id"], phase=phase, status="open", limit=200
    )
    if not rows:
        return None, f"no open task in phase {phase!r}"
    cooling = 0
    for task in rows:
        key = _attempt_key(campaign["id"], task["id"])
        if dry_run:
            if _attempt_free(store, key, moment, settings["retry_after_seconds"]):
                return task, ""
            cooling += 1
            continue
        if _claim_lease(
            store,
            key,
            moment,
            settings["retry_after_seconds"],
            {"campaign": campaign["id"], "task": task["id"], "phase": phase},
        ):
            return task, ""
        cooling += 1
    return None, (
        f"{cooling} open task(s) in phase {phase!r} were attempted inside the "
        f"{settings['retry_after_seconds']}s retry window"
    )


# ── the one action ──────────────────────────────────────────────────────────


def _context(
    store: TasksStore, campaign: dict[str, Any], task: dict[str, Any]
) -> dict[str, Any]:
    project = store.get_project(campaign["project_id"]) or {}
    return {
        "project": campaign["project_id"],
        "project_title": project.get("title") or campaign["project_id"],
        "campaign": campaign["id"],
        "campaign_id": campaign["id"],
        "campaign_title": campaign.get("title") or campaign["id"],
        "campaign_phase": campaign.get("phase") or "",
        "campaign_goal": campaign.get("goal") or "",
        "campaign_workspace": str(CAM.campaign_workspace(campaign, store=store)),
        "task": task["id"],
        "task_title": task["title"],
        "task_notes": task.get("notes") or "",
        "task_due": task.get("due_at") or "",
    }


def _agent_action(
    campaign: dict[str, Any], context: dict[str, Any], settings: dict[str, Any]
) -> dict[str, Any]:
    """The one action this lane may run — and the guard that keeps it the only one."""
    prompt = A.render_template(settings["prompt"], context).strip()
    if not prompt:
        raise WorkerError(
            "automations.campaigns.prompt renders empty — give it a template or unset it"
        )
    action = {
        "id": f"campaign-worker:{campaign['id']}",
        "kind": "agent_run",
        "config": {
            "prompt": prompt,
            "agent": settings["agent"],
            "timeout": int(settings["timeout"]),
        },
    }
    # The campaign lane runs `agent_run` unattended. Every other kind keeps its
    # approval card, so a change here that broadened the lane would fail loudly
    # instead of quietly bypassing the gate.
    if action["kind"] != "agent_run" or not A.requires_approval(action):
        raise WorkerError("the campaign worker only executes agent_run inside the campaign lane")
    return action


# ── the pass ────────────────────────────────────────────────────────────────


def _plan(
    store: TasksStore,
    campaign: dict[str, Any],
    *,
    moment: datetime,
    settings: dict[str, Any],
    summary: dict[str, Any],
) -> dict[str, Any]:
    """Dry run: read-only. No lease, no attempt claim, no event, no spawn."""
    task, reason = _next_task(
        store, campaign, moment=moment, settings=settings, dry_run=True
    )
    summary.update(campaign=campaign["id"], phase=campaign.get("phase"))
    if task is None:
        progress = CAM.campaign_progress(store, campaign, now=moment)
        summary.update(
            status="skipped",
            reason=reason,
            would_advance=bool(progress["can_advance"]),
            advance_blocker=progress["advance_blocker"],
        )
        return summary
    context = _context(store, campaign, task)
    action = _agent_action(campaign, context, settings)
    budget = CAM.budget_status(campaign, now=moment)
    if budget["exhausted"]:
        summary.update(
            status="skipped",
            reason=(
                f"budget is exhausted ({budget['reason']}) — a run would be refused"
                " before it spawned"
            ),
            task=task["id"],
            budget=budget,
            would_refuse=True,
        )
        return summary
    summary.update(
        status="planned",
        reason=f"would run agent_run on {task['title']!r}",
        task=task["id"],
        action={**action["config"], "kind": action["kind"]},
        budget=budget,
    )
    return summary


def _receipt_summary(receipt: dict[str, Any]) -> dict[str, Any]:
    """The compact receipt the CLI/summary prints; the full row stays in the journal."""
    return {
        "receipt_id": receipt.get("receipt_id"),
        "kind": receipt.get("kind"),
        "outcome": receipt.get("outcome"),
        "round": receipt.get("round"),
    }


def _journal_run(
    store: TasksStore,
    campaign: dict[str, Any],
    task: dict[str, Any],
    result: dict[str, Any],
    tokens: int,
    *,
    agent: str,
    moment: datetime,
    evidence: list[str],
    round_no: int | None,
) -> dict[str, Any]:
    """One receipt per run, in the campaign-layer shape, citing real evidence."""
    ok = bool(result.get("ok"))
    return CAM.journal_receipt(
        store,
        campaign["id"],
        kind="agent_run",
        outcome="succeeded" if ok else "failed",
        result=f"agent_run on {task['id']} ({result.get('status') or 'unknown'})",
        evidence=evidence,
        tokens=tokens,
        round_no=round_no,
        metadata={
            "task": task["id"],
            "phase": campaign.get("phase"),
            "agent": agent,
            "worker": True,
            "status": result.get("status"),
        },
        now=moment,
    )


def _advance_if_allowed(
    store: TasksStore,
    campaign: dict[str, Any],
    *,
    moment: datetime,
    summary: dict[str, Any],
) -> bool:
    """Advance exactly when the phase gate allows it; report a refusal."""
    progress = CAM.campaign_progress(store, campaign, now=moment)
    summary["advance_blocker"] = progress["advance_blocker"]
    if not progress["can_advance"]:
        return False
    try:
        advanced = CAM.advance_campaign(store, campaign["id"], now=moment)
    except CAM.CampaignError as exc:
        summary.setdefault("errors", []).append(f"advance refused: {exc}")
        return False
    summary["advanced_to"] = advanced["to"]
    summary["phase"] = advanced["to"]
    return True


def _work(
    store: TasksStore,
    campaign: dict[str, Any],
    *,
    moment: datetime,
    settings: dict[str, Any],
    summary: dict[str, Any],
    config: dict[str, Any] | None = None,
    agent_runner: Any = None,
) -> dict[str, Any]:
    campaign = store.get_campaign(campaign["id"]) or campaign
    summary.update(campaign=campaign["id"], phase=campaign.get("phase"))

    # The claim and the run are not one transaction: the operator can pause or
    # block the campaign in between, so the state is re-read under the lease.
    stale = _state_skip(campaign)
    if stale:
        summary.update(status="skipped", reason=stale)
        _event(
            store,
            "campaign.worker_skipped",
            "ok",
            {"reason": stale, "phase": campaign.get("phase")},
            campaign=campaign,
            now=moment,
        )
        return summary

    _event(
        store,
        "campaign.worker_claimed",
        "ok",
        {"phase": campaign.get("phase"), "claim": _lease_key(campaign["id"])},
        campaign=campaign,
        now=moment,
    )

    # Budget first: the refusal checkpoints the campaign before anything spawns.
    refusal = CAM.enforce_agent_budget(store, campaign["id"], action="agent_run", now=moment)
    if refusal is not None:
        fresh = refusal["campaign"]
        summary.update(
            status="refused",
            reason=refusal["detail"],
            blocker=refusal["blocker"],
            budget=CAM.budget_status(fresh, now=moment),
            usage=dict(fresh.get("used") or {}),
        )
        _event(
            store,
            "campaign.worker_refused",
            "blocked",
            {"reason": refusal["blocker"], "phase": fresh.get("phase")},
            campaign=fresh,
            now=moment,
        )
        return summary

    task, reason = _next_task(
        store, campaign, moment=moment, settings=settings, dry_run=False
    )
    if task is None:
        summary.update(status="skipped", reason=reason)
        if _advance_if_allowed(store, campaign, moment=moment, summary=summary):
            summary.update(
                status="advanced",
                reason=f"advanced to phase {summary['advanced_to']!r} ({reason})",
            )
            _event(
                store,
                "campaign.worker_advanced",
                "ok",
                {"to": summary["advanced_to"], "reason": reason},
                campaign=campaign,
                now=moment,
            )
        else:
            _event(
                store,
                "campaign.worker_skipped",
                "ok",
                {"reason": reason, "phase": campaign.get("phase")},
                campaign=campaign,
                now=moment,
            )
        return summary

    attempt_key = _attempt_key(campaign["id"], task["id"])
    context = _context(store, campaign, task)
    action = _agent_action(campaign, context, settings)
    summary.update(
        task=task["id"],
        action={**action["config"], "kind": action["kind"]},
        budget=CAM.budget_status(campaign, now=moment),
    )
    result = _run(
        A.execute_action(
            action,
            context,
            store=store,
            now=moment,
            config=config,
            agent_runner=agent_runner,
        )
    )
    tokens = A.tokens_used(result)
    ok = bool(result.get("ok"))
    fresh = store.get_campaign(campaign["id"]) or campaign
    if result.get("status") == "blocked":
        # Another process spent the budget between the pre-check and the gated
        # call, so the engine refused before spawning. Nothing ran: free the
        # attempt window, journal no run, and report the refusal.
        store.release_claim(attempt_key)
        summary.update(
            status="refused",
            reason=str(result.get("detail") or "the campaign budget is exhausted"),
            blocker=result.get("blocker"),
            usage=dict(fresh.get("used") or {}),
            budget=CAM.budget_status(fresh, now=moment),
        )
        _event(
            store,
            "campaign.worker_refused",
            "blocked",
            {"reason": result.get("blocker"), "task": task["id"], "phase": campaign.get("phase")},
            campaign=fresh,
            now=moment,
        )
        return summary
    fresh_task = store.get_task(task["id"]) or task
    summary.update(
        status="ran",
        reason=str(result.get("detail") or result.get("status") or ""),
        blocker=result.get("blocker"),
        usage=dict(fresh.get("used") or {}),
        budget=CAM.budget_status(fresh, now=moment),
        result={
            "ok": ok,
            "status": result.get("status"),
            "agent": result.get("agent") or settings["agent"],
            "exit_code": result.get("exit_code"),
            "tokens": tokens,
            "detail": str(result.get("detail") or "")[-2000:],
        },
    )
    _event(
        store,
        "campaign.worker_run",
        "ok" if ok else "failed",
        {
            "task": task["id"],
            "task_title": task["title"],
            "phase": campaign.get("phase"),
            "agent": summary["result"]["agent"],
            "status": result.get("status"),
            "tokens": tokens,
            "exit_code": result.get("exit_code"),
        },
        campaign=fresh,
        now=moment,
    )

    if fresh.get("state") == "blocked":
        # The failure-streak or token cap was hit while accounting the run. The
        # engine already wrote the blocked checkpoint (its refusal is the record),
        # so journal the run itself and stop — do not overwrite that checkpoint.
        existing = fresh.get("checkpoint") or {}
        receipt = _journal_run(
            store,
            fresh,
            task,
            result,
            tokens,
            agent=summary["result"]["agent"],
            moment=moment,
            evidence=list(existing.get("evidence") or []),
            round_no=int(existing.get("round") or 0) or None,
        )
        summary.update(
            blocked_after=True,
            blocker=fresh.get("blocker"),
            checkpoint=(
                {
                    "round": existing.get("round"),
                    "status": existing.get("status"),
                    "path": None,
                }
                if existing
                else None
            ),
            receipt=_receipt_summary(receipt),
        )
        return summary

    finished = fresh_task.get("status") in ("done", "cancelled")
    done = [f"{task['id']}: {task['title']}"] if finished else []
    next_items = [] if finished else [f"{task['id']}: {task['title']}"]
    checkpoint = CAM.record_checkpoint(
        store,
        fresh["id"],
        status="in_progress",
        done=done,
        next=next_items,
        risks=[str(result.get("detail") or "")[-500:]] if not ok else [],
        now=moment,
    )
    receipt = _journal_run(
        store,
        fresh,
        task,
        result,
        tokens,
        agent=summary["result"]["agent"],
        moment=moment,
        evidence=list(checkpoint["checkpoint"].get("evidence") or []),
        round_no=int(checkpoint["checkpoint"].get("round") or 0),
    )
    summary.update(
        checkpoint={
            "round": checkpoint["checkpoint"].get("round"),
            "status": checkpoint["checkpoint"].get("status"),
            "path": checkpoint["paths"]["json"],
        },
        receipt=_receipt_summary(receipt),
    )

    fresh = store.get_campaign(fresh["id"]) or fresh
    if _advance_if_allowed(store, fresh, moment=moment, summary=summary):
        _event(
            store,
            "campaign.worker_advanced",
            "ok",
            {"to": summary["advanced_to"], "task": task["id"]},
            campaign=fresh,
            now=moment,
        )
    return summary


async def run_once_async(
    store: TasksStore,
    *,
    campaign: str | None = None,
    dry_run: bool = False,
    once: bool = False,
    now: datetime | None = None,
    config: dict[str, Any] | None = None,
    agent_runner: Any = None,
) -> dict[str, Any]:
    """One worker pass: claim one campaign and run at most one action.

    ``once=True`` stops at the first candidate (so a skip is reported as-is);
    the default falls through to the next active campaign when the first one is
    paused, cooling down or leased by another process.
    """
    moment = now or utcnow()
    settings = C.campaigns(config)
    summary: dict[str, Any] = {
        "at": iso(moment),
        "dry_run": bool(dry_run),
        "auto_run": settings["auto_run"],
        "status": "idle",
        "reason": "",
        "campaign": None,
        "task": None,
        "phase": None,
        "claimed": False,
        "blocked_after": False,
        "would_refuse": False,
        "action": None,
        "result": None,
        "usage": None,
        "budget": None,
        "checkpoint": None,
        "receipt": None,
        "advanced_to": None,
        "advance_blocker": None,
        "errors": [],
    }

    if campaign:
        row = store.find_campaign(str(campaign))
        if row is None:
            raise WorkerError(f"no campaign matches {campaign!r}")
        candidates = [row]
    else:
        candidates = store.list_campaigns(state="active", limit=100)
    if not candidates:
        summary.update(status="idle", reason="no active campaign")
        return summary

    if not settings["auto_run"] and not dry_run:
        summary.update(
            status="disabled",
            reason=(
                f"{OPT_IN_KEY} is false — the campaign worker claims and spawns nothing"
                f" until the operator opts in with: navig config set {OPT_IN_KEY} true"
            ),
        )
        return summary

    skipped: list[str] = []
    for row in candidates:
        reason = _state_skip(row)
        if reason:
            summary.update(status="skipped", reason=reason, campaign=row["id"],
                           phase=row.get("phase"))
            _event(
                store,
                "campaign.worker_skipped",
                "ok",
                {"reason": reason, "phase": row.get("phase")},
                campaign=row,
                now=moment,
            )
            skipped.append(f"{row['id']}: {reason}")
            if campaign or once:
                return summary
            continue

        if dry_run:
            return _plan(store, row, moment=moment, settings=settings, summary=summary)

        lease = _lease_key(row["id"])
        if not _claim_lease(
            store, lease, moment, settings["lease_seconds"], {"campaign": row["id"]}
        ):
            reason = "another worker holds this campaign's claim"
            summary.update(status="skipped", reason=reason, campaign=row["id"],
                           phase=row.get("phase"))
            _event(
                store,
                "campaign.worker_skipped",
                "ok",
                {"reason": reason, "phase": row.get("phase")},
                campaign=row,
                now=moment,
            )
            skipped.append(f"{row['id']}: {reason}")
            if campaign or once:
                return summary
            continue

        summary["claimed"] = True
        try:
            return _work(
                store, row, moment=moment, settings=settings, summary=summary,
                config=config, agent_runner=agent_runner,
            )
        finally:
            store.release_claim(lease)

    summary.update(
        status="skipped" if skipped else "idle",
        reason="; ".join(skipped) if skipped else "no active campaign accepted work",
    )
    return summary


def run_once(
    store: TasksStore,
    *,
    campaign: str | None = None,
    dry_run: bool = False,
    once: bool = False,
    now: datetime | None = None,
    config: dict[str, Any] | None = None,
    agent_runner: Any = None,
) -> dict[str, Any]:
    """Synchronous ``run_once_async`` — what the CLI and cron call."""
    return _run(
        run_once_async(
            store,
            campaign=campaign,
            dry_run=dry_run,
            once=once,
            now=now,
            config=config,
            agent_runner=agent_runner,
        )
    )


__all__ = [
    "ATTEMPT_KEY",
    "LEASE_KEY",
    "OPT_IN_KEY",
    "STATUSES",
    "WorkerError",
    "run_once",
    "run_once_async",
]
