"""Render the ledger as a human (markdown) or machine (JSON) report."""

from __future__ import annotations

import json
from collections import Counter, defaultdict

from .ledger import BLOCKING_STATUSES, OPEN_STATUSES, Ledger


def render_json(led: Ledger) -> str:
    return json.dumps({"summary": led.summary(), "findings": led.select()}, indent=2, default=str)


def _component(path: str | None) -> str:
    parts = (path or "(review body)").split("/")
    depth = 3 if parts[0] == "core" and len(parts) > 3 else 2
    return "/".join(parts[:depth]) if len(parts) > depth else (path or "(review body)")


def render_markdown(led: Ledger) -> str:
    s = led.summary()
    lines = [f"# Review debt — {led.repo}", ""]
    cp = s["checkpoint"]
    lines.append(f"Scanned {cp.get('total_prs', '?')} PRs (last sync {cp.get('last_sync', 'never')}, "
                 f"full import {'complete' if cp.get('full_complete') else 'INCOMPLETE'}). "
                 f"{s['findings']} findings on {s['prs_with_findings']} PRs; "
                 f"{s['unresolved_on_github']} threads unresolved on GitHub.")
    lines += ["", "## By status", "", "| Status | Count |", "|---|---:|"]
    lines += [f"| {k} | {v} |" for k, v in s["by_status"].items()]
    lines += ["", "## By severity × status", "", "| Severity | Open | Confirmed open | Closed |", "|---|---:|---:|---:|"]
    sev: dict[str, Counter] = defaultdict(Counter)
    for f in led.findings.values():
        st = f.get("status")
        bucket = "confirmed" if st in BLOCKING_STATUSES else "open" if st in OPEN_STATUSES else "closed"
        sev[f.get("severity") or "-"][bucket] += 1
    for k in sorted(sev):
        c = sev[k]
        lines.append(f"| {k} | {c['open'] + c['confirmed']} | {c['confirmed']} | {c['closed']} |")
    comp = Counter(_component(f.get("path")) for f in led.findings.values() if f.get("status") in BLOCKING_STATUSES)
    if comp:
        lines += ["", "## Confirmed open by component", "", "| Component | Findings |", "|---|---:|"]
        lines += [f"| `{k}` | {v} |" for k, v in comp.most_common(30)]
    confirmed = [f for f in led.select() if f.get("status") in BLOCKING_STATUSES]
    if confirmed:
        lines += ["", "## Confirmed open", "", "| PR | Sev | Finding | Where now | Fix |", "|---|---|---|---|---|"]
        for f in confirmed:
            title = (f.get("title") or "").replace("|", "\\|")
            where = (f.get("current_location") or f.get("path") or "").replace("|", "\\|")
            fix = f.get("remediation") or ""
            lines.append(f"| [#{f['pr']}]({f.get('url')}) | {f.get('severity') or '-'} | {title} | `{where}` | {fix} |")
    return "\n".join(lines) + "\n"
