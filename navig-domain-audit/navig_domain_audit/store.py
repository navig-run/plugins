"""Audit storage — one JSON per run, plus `latest` pointers, under ~/.navig.

Layout::

    ~/.navig/domain-audit/<domain>/<YYYYMMDDTHHMMSSZ>.json
    ~/.navig/domain-audit/<domain>/<YYYYMMDDTHHMMSSZ>.md
    ~/.navig/domain-audit/<domain>/latest.json      # copy of the newest run
    ~/.navig/domain-audit/<domain>/latest.md

``NAVIG_DOMAIN_AUDIT_DIR`` overrides the root (tests, CI, shared volumes).
Deliberately outside the repo: an audit is machine state, not source code.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

__all__ = ["root", "save", "load", "latest", "history", "domain_dir"]


def root() -> Path:
    override = os.environ.get("NAVIG_DOMAIN_AUDIT_DIR")
    base = Path(override) if override else Path.home() / ".navig" / "domain-audit"
    base.mkdir(parents=True, exist_ok=True)
    return base


def domain_dir(domain: str) -> Path:
    safe = domain.strip().lower().rstrip(".")
    if not safe or "/" in safe or "\\" in safe or ".." in safe:
        raise ValueError(f"unsafe domain name: {domain!r}")
    path = root() / safe
    path.mkdir(parents=True, exist_ok=True)
    return path


def _stamp(moment: str | None = None) -> str:
    if moment:
        try:
            parsed = datetime.fromisoformat(moment.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        except ValueError:
            pass
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def save(report: dict, markdown: str) -> dict:
    """Persist a run; returns the paths written."""
    domain = report["domain"]
    directory = domain_dir(domain)
    stamp = _stamp((report.get("meta") or {}).get("started_at"))
    json_path = directory / f"{stamp}.json"
    md_path = directory / f"{stamp}.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    md_path.write_text(markdown, encoding="utf-8")
    shutil.copyfile(json_path, directory / "latest.json")
    shutil.copyfile(md_path, directory / "latest.md")
    return {
        "json": str(json_path),
        "markdown": str(md_path),
        "latest_json": str(directory / "latest.json"),
        "latest_markdown": str(directory / "latest.md"),
    }


def load(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def latest(domain: str) -> dict | None:
    path = domain_dir(domain) / "latest.json"
    if not path.exists():
        return None
    return load(path)


def history(domain: str, *, limit: int = 20) -> list[dict]:
    directory = domain_dir(domain)
    files = sorted(
        (p for p in directory.glob("*.json") if p.name != "latest.json"),
        key=lambda p: p.name,
        reverse=True,
    )
    runs = []
    for path in files[:limit]:
        try:
            payload = load(path)
        except (OSError, json.JSONDecodeError):
            continue
        runs.append(
            {
                "file": str(path),
                "started_at": (payload.get("meta") or {}).get("started_at"),
                "score": (payload.get("score") or {}).get("total"),
                "band": (payload.get("score") or {}).get("band"),
            }
        )
    return runs
