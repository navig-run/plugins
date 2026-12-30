"""Attribution — pull what NAVIG Social already measured, and say what it did not.

Distribution never invents a number. This module reads NAVIG Social's own
campaign scorecard (publishes, clicks, views) and writes those measurements into
the project's analytics ledger, keyed by campaign and by the channel that
carries them. Anything Social did not measure stays absent, and the funnel
reports it as "not measured" rather than zero.
"""

from __future__ import annotations

from typing import Any

from .store import DistributionStore, utcnow

#: Social's metric names → the event kinds this app records.
METRICS = {"clicks", "views", "likes", "replies", "shares", "reach"}


def _scorecard():
    """NAVIG Social's report, or None when the plugin is absent."""
    try:
        from navig_social.social.report import campaign_scorecard

        return campaign_scorecard
    except Exception:  # noqa: BLE001 — absence is a state, not a crash
        return None


def availability() -> dict[str, Any]:
    scorecard = _scorecard()
    return {"available": scorecard is not None,
            "error": None if scorecard is not None else "navig-social is not installed"}


def _channel_for(store: DistributionStore, project_id: str, campaign_id: str,
                 network: str) -> str | None:
    """The channel a Social network row belongs to, when the campaign names one."""
    for link in store.list_campaign_channels(campaign_id):
        channel = store.get_channel(link["channel_id"]) or {}
        if str(channel.get("platform")) == network:
            return str(link["channel_id"])
    return None


def sync_from_social(store: DistributionStore, project_id: str, *,
                     apply: bool = True) -> dict[str, Any]:
    """Copy Social's per-network measurements into this project's ledger."""
    scorecard = _scorecard()
    if scorecard is None:
        return {"ok": False, "available": False, "error": "navig-social is not installed",
                "events": 0, "campaigns": 0}
    if not store.get_project(project_id):
        raise KeyError(f"project not found: {project_id}")

    events: list[dict[str, Any]] = []
    skipped: list[str] = []
    campaigns = store.list_campaigns(project_id)
    for campaign in campaigns:
        try:
            card = scorecard(campaign["id"])
        except Exception as exc:  # noqa: BLE001
            skipped.append(f"{campaign['id']}: {exc}")
            continue
        for row in (card or {}).get("networks") or []:
            network = str(row.get("network") or "")
            if not network:
                continue
            channel_id = _channel_for(store, project_id, campaign["id"], network)
            for metric in sorted(METRICS):
                value = row.get(metric)
                if value is None:
                    continue
                try:
                    numeric = float(value)
                except (TypeError, ValueError):
                    continue
                if numeric <= 0:
                    continue
                events.append({
                    "project_id": project_id,
                    "campaign_id": campaign["id"],
                    "channel_id": channel_id,
                    "publication_id": None,
                    "kind": metric,
                    "value": numeric,
                    "url": row.get("link"),
                    "ref": None,
                    "utm": {"network": network},
                    "source": "social",
                    "occurred_at": utcnow(),
                })

    written = 0
    if apply:
        for event in events:
            store.add_event(event)
            written += 1
    return {
        "ok": True,
        "available": True,
        "apply": apply,
        "campaigns": len(campaigns),
        "networks_measured": len([e for e in events]),
        "events": written if apply else len(events),
        "skipped": skipped,
        "note": ("Only what NAVIG Social measured is copied. A network with no "
                 "measurement stays absent, and the funnel shows it as not measured."),
    }


def record_visit(store: DistributionStore, *, project_id: str, ref: str,
                 url: str | None = None, channel_id: str | None = None,
                 campaign_id: str | None = None, source: str = "landing") -> dict[str, Any]:
    """Record one attributable arrival (a landing page calling back with its ref)."""
    if not store.get_project(project_id):
        raise KeyError(f"project not found: {project_id}")
    if not ref:
        raise ValueError("a visit needs the ref it arrived with")
    event = {
        "project_id": project_id,
        "campaign_id": campaign_id,
        "channel_id": channel_id,
        "publication_id": None,
        "kind": "visit",
        "value": 1,
        "url": url,
        "ref": ref,
        "utm": {},
        "source": source,
        "occurred_at": utcnow(),
    }
    event_id = store.add_event(event)
    return {"id": event_id, **event}


def funnel(store: DistributionStore, project_id: str) -> dict[str, Any]:
    """The project's funnel with an explicit measured/unmeasured state per step."""
    project = store.get_project(project_id) or {}
    events = store.analytics_summary(project_id)
    steps = (project.get("attribution") or {}).get("funnel") or []
    return {
        "project_id": project_id,
        "steps": [
            {"step": step, "measured": step in events,
             "value": events.get(step, {}).get("total") if step in events else None}
            for step in steps
        ],
        "sources": sorted({str(e.get("source")) for e in [events] if e}),
        "measured_kinds": sorted(events),
    }
