"""The review-debt ledger: one restart-safe JSON file per repository.

Source fields (body, thread state, …) are refreshed by every scan; the
verdict fields (status, evidence, confidence, history) belong to whoever
verified the finding and a re-scan never overwrites them. A GitHub
"resolved" flag is recorded, but it is never a verdict.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from navig_sdk.files import atomic_write_json, load_json_for_update

SCHEMA_VERSION = 1

STATUSES = (
    "new", "triaging", "reproduced", "confirmed_open", "already_fixed", "superseded",
    "false_positive", "not_applicable", "needs_human_review", "fix_in_progress",
    "fix_pr_open", "verified_fixed", "blocked", "reopened",
)
# Still review debt: the defect exists, or nobody has looked yet.
OPEN_STATUSES = frozenset({
    "new", "triaging", "reproduced", "confirmed_open", "needs_human_review",
    "fix_in_progress", "fix_pr_open", "blocked", "reopened",
})
# Proven present — the only statuses a landing check may block on.
BLOCKING_STATUSES = frozenset({"confirmed_open", "reproduced", "reopened"})
CLOSED_STATUSES = frozenset(STATUSES) - OPEN_STATUSES

_VERDICT_FIELDS = ("status", "confidence", "evidence", "current_location", "fix_plan",
                   "effort", "platform", "owner_gated", "duplicate_of", "remediation",
                   "verified_at", "history")


class LedgerError(Exception):
    pass


def default_path(config_root: Path, repo: str) -> Path:
    owner, _, name = repo.partition("/")
    return config_root / "github" / "reviews" / f"{owner}__{name}.json"


class Ledger:
    def __init__(self, path: Path, repo: str) -> None:
        self.path = path
        self.repo = repo
        self.checkpoint: dict[str, Any] = {}
        self.findings: dict[str, dict[str, Any]] = {}
        self._load()

    # -- persistence ------------------------------------------------------
    def _load(self) -> None:
        if not self.path.exists():
            return
        # load_json_for_update raises on an unreadable file instead of handing
        # back {} — a failed read must never become an empty ledger on save.
        data = load_json_for_update(self.path)
        if not isinstance(data, dict):
            raise LedgerError(f"ledger {self.path} is not a JSON object")
        if data.get("version", 0) > SCHEMA_VERSION:
            raise LedgerError(f"ledger {self.path} is schema v{data['version']}; this build reads v{SCHEMA_VERSION}")
        self.checkpoint = data.get("checkpoint") or {}
        self.findings = data.get("findings") or {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(
            {"version": SCHEMA_VERSION, "repo": self.repo, "checkpoint": self.checkpoint,
             "findings": self.findings},
            self.path,
        )

    # -- source side ------------------------------------------------------
    def upsert(self, record: dict[str, Any]) -> str:
        """Insert or refresh one extracted finding. Returns 'new' | 'updated' | 'same'."""
        fid = record["id"]
        cur = self.findings.get(fid)
        if cur is None:
            self.findings[fid] = {**record, "status": "new", "history": []}
            return "new"
        changed = False
        for key, value in record.items():
            if key in _VERDICT_FIELDS:
                continue
            if cur.get(key) != value:
                cur[key] = value
                changed = True
        return "updated" if changed else "same"

    # -- verdict side -----------------------------------------------------
    def set_verdict(self, fid: str, status: str, *, evidence: str = "", by: str = "operator",
                    at: str | None = None, **extra: Any) -> dict[str, Any]:
        if status not in STATUSES:
            raise LedgerError(f"unknown status {status!r} (one of: {', '.join(STATUSES)})")
        cur = self.findings.get(fid)
        if cur is None:
            raise LedgerError(f"no finding {fid!r}")
        prev = cur.get("status")
        if prev in ("verified_fixed", "already_fixed") and status in BLOCKING_STATUSES:
            status = "reopened"  # a fixed finding that is present again is a regression
        cur.setdefault("history", []).append(
            {"from": prev, "to": status, "by": by, "at": at, "evidence": evidence})
        cur["status"] = status
        cur["evidence"] = evidence
        if at:
            cur["verified_at"] = at
        for key, value in extra.items():
            if key in _VERDICT_FIELDS and value not in (None, ""):
                cur[key] = value
        return cur

    def resolve_ref(self, ref: str) -> str | None:
        """Find a finding by id, source url, or source comment id."""
        if ref in self.findings:
            return ref
        for fid, f in self.findings.items():
            if ref in (f.get("url"), f.get("source_id")):
                return fid
        return None

    # -- queries ----------------------------------------------------------
    def select(self, *, status: str | None = None, severity: str | None = None,
               provider: str | None = None, pr: int | None = None,
               open_only: bool = False) -> list[dict[str, Any]]:
        rows = []
        for f in self.findings.values():
            if status and f.get("status") != status:
                continue
            if severity and (f.get("severity") or "-") != severity.upper():
                continue
            if provider and f.get("provider") != provider:
                continue
            if pr is not None and f.get("pr") != pr:
                continue
            if open_only and f.get("status") not in OPEN_STATUSES:
                continue
            rows.append(f)
        sev_rank = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
        return sorted(rows, key=lambda f: (sev_rank.get(f.get("severity") or "", 9), -int(f.get("pr") or 0)))

    def blocking(self, *, pr: int | None = None, max_severity: str = "P1") -> list[dict[str, Any]]:
        limit = int(max_severity[1])
        return [
            f for f in self.select(pr=pr)
            if f.get("status") in BLOCKING_STATUSES
            and (f.get("severity") or "P9")[1:].isdigit() and int((f.get("severity") or "P9")[1]) <= limit
        ]

    def duplicate_groups(self) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = {}
        for fid, f in self.findings.items():
            groups.setdefault(f.get("fingerprint") or fid, []).append(fid)
        return {k: v for k, v in groups.items() if len(v) > 1}

    def summary(self) -> dict[str, Any]:
        fs = list(self.findings.values())
        return {
            "repo": self.repo,
            "findings": len(fs),
            "prs_with_findings": len({f.get("pr") for f in fs}),
            "open": sum(f.get("status") in OPEN_STATUSES for f in fs),
            "blocking_p0_p1": len(self.blocking()),
            "by_status": dict(Counter(f.get("status") for f in fs).most_common()),
            "by_severity": dict(Counter(f.get("severity") or "-" for f in fs).most_common()),
            "by_provider": dict(Counter(f.get("provider") for f in fs).most_common()),
            "unresolved_on_github": sum(f.get("kind") == "thread" and not f.get("thread_resolved") for f in fs),
            "duplicate_groups": len(self.duplicate_groups()),
            "checkpoint": self.checkpoint,
        }
