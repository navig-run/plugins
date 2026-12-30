"""Keep NAVIG's own cron holding the daily review.

Two paths, in order:

1. **In-process** — when the gateway is booting, ``get_live_service()`` returns
   the live :class:`CronService`; adding a job there is atomic with its store.
2. **Gateway HTTP** — from a CLI/tick process, the authenticated cron API is the
   only writer that the live daemon will not clobber.

If neither is available the function reports honestly and prints the exact
``navig cron add`` an operator can run — it never writes ``cron_jobs.json``
behind the daemon's back.
"""

from __future__ import annotations

from typing import Any

from . import config as C

REVIEW_JOB_NAME = "NAVIG tasks · daily review"
REVIEW_COMMAND = "navig tasks review --json"
_API_TIMEOUT = 3.0


def _matching_job(jobs: list[Any]) -> Any | None:
    for job in jobs:
        name = str(getattr(job, "name", "") or (job.get("name") if isinstance(job, dict) else ""))
        command = str(
            getattr(job, "command", "") or (job.get("command") if isinstance(job, dict) else "")
        )
        if name == REVIEW_JOB_NAME or "tasks review" in command:
            return job
    return None


def _job_id(job: Any) -> str:
    if isinstance(job, dict):
        return str(job.get("id") or "")
    return str(getattr(job, "id", "") or "")


def _job_schedule(job: Any) -> str:
    if isinstance(job, dict):
        return str(job.get("schedule") or "")
    return str(getattr(job, "schedule", "") or "")


def ensure_review_schedule(
    *,
    config: dict[str, Any] | None = None,
    time_text: str | None = None,
    force: bool = False,
    once: bool = False,
) -> dict[str, Any]:
    """Create/refresh the daily review cron job. Returns a report, never raises."""
    review = C.review(config)
    hour_minute = C.normalize_time(time_text or review["time"])
    schedule = C.cron_expression(hour_minute)
    report: dict[str, Any] = {
        "scheduled": False,
        "time": hour_minute,
        "schedule": schedule,
        "command": REVIEW_COMMAND,
        "job": None,
        "source": "",
        "reason": "",
        "tick_command": (
            'navig cron add "NAVIG tasks tick" "* * * * *" "navig tasks tick"'
        ),
    }
    if not review["enabled"]:
        report["reason"] = "automations.review.enabled is false"
        return report
    if once:
        try:
            from navig.telegram.daily_once import daily_once

            if not daily_once("tasks:review-schedule", window_hours=6):
                report["reason"] = "schedule already checked in the last 6 hours"
                return report
        except Exception:  # noqa: BLE001 — the guard is an optimisation, not a gate
            pass

    live = _live_service()
    if live is not None:
        return _ensure_in_process(live, schedule=schedule, force=force, report=report)
    return _ensure_over_http(schedule=schedule, force=force, report=report)


def _live_service() -> Any | None:
    try:
        from navig.scheduler.cron_service import get_live_service

        return get_live_service()
    except Exception:  # noqa: BLE001
        return None


def _ensure_in_process(
    service: Any, *, schedule: str, force: bool, report: dict[str, Any]
) -> dict[str, Any]:
    report["source"] = "cron service"
    try:
        existing = _matching_job(service.list_jobs())
        # a changed automations.review.time is a replacement, not a no-op
        replace = force or (
            existing is not None
            and _job_schedule(existing) not in ("", schedule)
        )
        if existing is not None and not replace:
            report.update(scheduled=True, reason="already installed", job=_job_id(existing))
            return report
        if existing is not None:
            service.remove_job(_job_id(existing))
        job = service.add_job(REVIEW_JOB_NAME, schedule, REVIEW_COMMAND, enabled=True)
        report.update(
            scheduled=True,
            reason="installed" if existing is None else "replaced",
            job=_job_id(job),
            next_run=str(getattr(job, "next_run", "") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        report["reason"] = f"cron service refused the job: {exc}"
    return report


def _ensure_over_http(*, schedule: str, force: bool, report: dict[str, Any]) -> dict[str, Any]:
    try:
        import requests
    except ImportError:
        report["reason"] = "the requests package is not installed; add the job by hand"
        return report
    try:
        from navig.gateway_client import (
            gateway_base_url,
            gateway_request_headers,
            unwrap_envelope,
        )
    except Exception as exc:  # noqa: BLE001
        report["reason"] = f"the gateway client is unavailable: {exc}"
        return report
    base = gateway_base_url()
    headers = gateway_request_headers()
    try:
        response = requests.get(f"{base}/cron/jobs", headers=headers, timeout=_API_TIMEOUT)
        if response.status_code != 200:
            report["reason"] = f"gateway answered HTTP {response.status_code}"
            return report
        payload = unwrap_envelope(response.json())
        jobs = (payload or {}).get("jobs") if isinstance(payload, dict) else []
        existing = _matching_job(list(jobs or []))
        replace = force or (
            existing is not None
            and _job_schedule(existing) not in ("", schedule)
        )
        if existing is not None and not replace:
            report.update(scheduled=True, source="gateway", job=_job_id(existing),
                          reason="already installed")
            return report
        if existing is not None:
            deleted = requests.delete(
                f"{base}/cron/jobs/{_job_id(existing)}", headers=headers, timeout=_API_TIMEOUT
            )
            if deleted.status_code != 200:
                report["reason"] = f"gateway refused to replace the job: HTTP {deleted.status_code}"
                return report
        created = requests.post(
            f"{base}/cron/jobs",
            headers=headers,
            json={
                "name": REVIEW_JOB_NAME,
                "schedule": schedule,
                "command": REVIEW_COMMAND,
                "enabled": True,
            },
            timeout=_API_TIMEOUT,
        )
        if created.status_code != 200:
            report["reason"] = f"gateway refused the job: HTTP {created.status_code}"
            return report
        body = unwrap_envelope(created.json())
        report.update(
            scheduled=True,
            source="gateway",
            job=str((body or {}).get("id") or "") if isinstance(body, dict) else "",
            reason="installed",
            next_run=str((body or {}).get("next_run") or "") if isinstance(body, dict) else "",
        )
    except Exception as exc:  # noqa: BLE001 — a stopped gateway is the normal case
        report["reason"] = f"gateway is not reachable: {exc}"
        report["how"] = f'navig cron add "{REVIEW_JOB_NAME}" "{schedule}" "{REVIEW_COMMAND}"'
    return report


__all__ = ["REVIEW_COMMAND", "REVIEW_JOB_NAME", "ensure_review_schedule"]
