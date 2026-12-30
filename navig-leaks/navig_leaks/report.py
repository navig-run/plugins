"""Reports: markdown, JSON, CSV — redacted unless the operator explicitly reveals.

WHY REDACTED IS NOT A FLAG WITH A DEFAULT
-----------------------------------------
A report is the artefact that leaves the machine: it goes into a ticket, an email, a
client handover. Making "redacted" a default that `--reveal` can flip in the same command
means the safe artefact and the dangerous one differ by one character of muscle memory.
So: reports are always redacted. Revealing identities is a separate, audited action
(`navig leaks search --reveal`), and there is no non-interactive bypass (spec §8.4).
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .errors import UsageError

if TYPE_CHECKING:
    from .search import ExposureCheck, SearchResult


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def _verdict(severity: str) -> str:
    return {
        "critical": "CRITICAL — act now",
        "high": "HIGH — act this week",
        "medium": "MEDIUM — schedule remediation",
        "low": "LOW — track",
        "info": "INFO — no action implied",
    }.get(severity, severity)


def render_check(check: ExposureCheck, fmt: str = "md") -> str:
    if fmt == "json":
        return json.dumps(check.as_dict(), indent=2, default=str)
    if fmt == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["field", "value"])
        for key, value in check.as_dict().items():
            writer.writerow([key, json.dumps(value) if isinstance(value, (list, dict)) else value])
        return buffer.getvalue()
    return _check_markdown(check)


def _check_markdown(check: ExposureCheck) -> str:
    from . import redact  # noqa: PLC0415

    lines = [
        f"# Exposure check — {redact.redact_identity(check.kind, check.subject)}",
        "",
        f"- **Result:** {'FOUND' if check.found else 'not found in this local corpus'}",
        f"- **Subject:** `{redact.redact_identity(check.kind, check.subject)}` ({check.kind})",
    ]
    if check.found:
        lines += [
            f"- **Sources:** {check.source_count}",
            f"- **Observations:** {check.occurrence_count}",
            f"- **First seen:** {check.first_seen or '—'}",
            f"- **Last seen:** {check.last_seen or '—'}",
            f"- **Severity:** {_verdict(check.severity)}",
            f"- **Data classes:** {', '.join(check.data_classes) or '—'}",
            f"- **Source types:** {', '.join(check.source_types) or '—'}",
            "",
            "## Recommended actions",
            "",
        ]
        lines += [f"{index}. {step}" for index, step in enumerate(check.recommendations, 1)]
    lines += ["", "## What this result does not mean", ""]
    lines += [f"- {limit}" for limit in check.limits]
    lines += ["", f"_Generated {_stamp()} by NAVIG LEAKS. Redacted by default._", ""]
    return "\n".join(lines)


def render_overview(overview: dict[str, Any], fmt: str = "md") -> str:
    if fmt == "json":
        return json.dumps(overview, indent=2, default=str)
    if fmt == "csv":
        return _overview_csv(overview)
    return _overview_markdown(overview)


def _overview_markdown(data: dict[str, Any]) -> str:
    scope = data.get("scope", {})
    lines = [
        f"# Exposure report — {scope.get('value', 'corpus')}",
        "",
        f"**Scope:** {scope.get('kind')} · **Severity:** {_verdict(str(data.get('severity', 'info')))}",
        "",
        "## Totals",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Records observed | {data.get('records', 0):,} |",
        f"| Distinct identities | {data.get('identities', 0):,} |",
        f"| Observations | {data.get('occurrences', 0):,} |",
        f"| Sources | {data.get('sources', 0):,} |",
        f"| Domains | {data.get('domains', 0):,} |",
        f"| First seen | {data.get('first_seen') or '—'} |",
        f"| Last seen | {data.get('last_seen') or '—'} |",
        "",
        "## Data classes",
        "",
    ]
    classes = data.get("data_classes") or []
    if classes:
        lines += ["| Class | Records |", "|---|---|"]
        lines += [f"| {entry['class']} | {entry['records']:,} |" for entry in classes]
    else:
        lines.append("_none recorded_")

    reuse = data.get("password_reuse") or {}
    if reuse:
        lines += [
            "",
            "## Password reuse",
            "",
            f"- Shared password groups: **{reuse.get('shared_password_groups', 0):,}**",
            f"- Identities involved: **{reuse.get('identities_involved', 0):,}**",
            f"- Largest group: **{reuse.get('largest_group', 0):,}**",
            f"- _{reuse.get('note', '')}_",
        ]

    timeline = data.get("timeline") or []
    if timeline:
        lines += ["", "## Timeline", "", "| Period | Records |", "|---|---|"]
        lines += [f"| {entry['period']} | {entry['records']:,} |" for entry in timeline[:24]]

    types = data.get("source_types") or []
    if types:
        lines += ["", "## Sources by type", "", "| Type | Records |", "|---|---|"]
        lines += [f"| {entry['type']} | {entry['records']:,} |" for entry in types]

    remediation = data.get("remediation") or []
    if remediation:
        lines += ["", "## Remediation priority", ""]
        lines += [f"{index}. {step}" for index, step in enumerate(remediation, 1)]

    limits = data.get("limits") or []
    if limits:
        lines += ["", "## Limits of this report", ""]
        lines += [f"- {limit}" for limit in limits]

    lines += ["", f"_Generated {_stamp()} by NAVIG LEAKS. Redacted by default._", ""]
    return "\n".join(lines)


def _overview_csv(data: dict[str, Any]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["section", "key", "value"])
    scope = data.get("scope", {})
    writer.writerow(["scope", "kind", scope.get("kind")])
    writer.writerow(["scope", "value", scope.get("value")])
    for key in ("records", "identities", "occurrences", "sources", "domains",
                "first_seen", "last_seen", "severity"):
        writer.writerow(["totals", key, data.get(key)])
    for entry in data.get("data_classes") or []:
        writer.writerow(["data_class", entry["class"], entry["records"]])
    for entry in data.get("source_types") or []:
        writer.writerow(["source_type", entry["type"], entry["records"]])
    for entry in data.get("timeline") or []:
        writer.writerow(["timeline", entry["period"], entry["records"]])
    for index, step in enumerate(data.get("remediation") or [], 1):
        writer.writerow(["remediation", index, step])
    return buffer.getvalue()


def render_search(result: SearchResult, fmt: str = "md") -> str:
    if fmt == "json":
        return json.dumps(result.as_dict(), indent=2, default=str)
    if fmt == "jsonl":
        return "\n".join(json.dumps(row, default=str) for row in result.rows)
    if fmt == "csv":
        buffer = io.StringIO()
        if result.rows:
            writer = csv.DictWriter(buffer, fieldnames=list(result.rows[0].keys()))
            writer.writeheader()
            writer.writerows(result.rows)
        return buffer.getvalue()
    lines = [
        f"# Search — `{result.query_text}`",
        "",
        f"{result.total:,} matching records · showing {len(result.rows)} "
        f"(offset {result.offset}, {result.elapsed_ms:.1f} ms)",
        "",
        "| Identity | Kind | Domain | Sources | First | Last | Data classes |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in result.rows:
        lines.append(
            f"| {row.get('identity')} | {row.get('identity_kind')} | {row.get('domain') or '—'} "
            f"| {row.get('source_count')} | {row.get('first_seen') or '—'} "
            f"| {row.get('last_seen') or '—'} | {', '.join(row.get('data_classes') or [])} |"
        )
    lines += ["", "_Identities are masked. Use `--reveal` to see them; that action is audited._", ""]
    return "\n".join(lines)


def write_report(path: Path, content: str) -> Path:
    if path.exists() and path.is_dir():
        raise UsageError(f"{path} is a directory")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path
