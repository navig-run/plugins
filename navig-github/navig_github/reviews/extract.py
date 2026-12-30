"""Turn GitHub PR review payloads into canonical finding records (pure, no I/O)."""

from __future__ import annotations

import hashlib
import re
from typing import Any

# Codex marks each finding with a shields.io badge: ![P1 Badge](...)
_BADGE = re.compile(r"!\[(P[0-3])\s*Badge\]\([^)]*\)", re.IGNORECASE)
_BARE_SEV = re.compile(r"\b(P[0-3])\b")
_SUB = re.compile(r"</?sub>", re.IGNORECASE)
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_FOOTER = re.compile(r"\n\s*Useful\? React with.*$", re.DOTALL)

# Bodies that only summarise a review, never a finding by themselves.
_SUMMARY_MARKERS = (
    "codex review",
    "didn't find any major issues",
    "pull request overview",
    "reviewed changes",
)


def provider_of(login: str | None) -> str:
    """Classify the reviewer: codex · copilot · bot · human."""
    name = (login or "").lower()
    if "codex" in name:
        return "codex"
    if "copilot" in name:
        return "copilot"
    if name.endswith("[bot]") or name in {"github-actions", "dependabot", "cloudflare-workers-and-pages"}:
        return "bot"
    return "human"


def _clean(body: str) -> str:
    return _FOOTER.sub("", _SUB.sub("", body or "")).strip()


def severity_of(body: str) -> str | None:
    """The reviewer's own priority (P0–P3), or None when it gave none."""
    m = _BADGE.search(body or "")
    if m:
        return m.group(1).upper()
    head = (body or "").strip().splitlines()[0] if (body or "").strip() else ""
    m = _BARE_SEV.search(head)
    return m.group(1).upper() if m else None


def title_of(body: str) -> str:
    text = _BADGE.sub("", _clean(body))
    m = _BOLD.search(text)
    if m:
        return " ".join(m.group(1).split())
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return first[:140]


def fingerprint(path: str | None, title: str) -> str:
    """Same defect reported on several PRs → same fingerprint."""
    norm = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    base = (path or "").replace("\\", "/").lower()
    return hashlib.sha1(f"{base}|{norm}".encode()).hexdigest()[:16]


def _record(repo: str, pr: dict[str, Any], *, kind: str, source_id: str, author: str | None,
            body: str, url: str, path: str | None = None, line: int | None = None,
            commit: str | None = None, part: int | None = None) -> dict[str, Any]:
    title = title_of(body)
    fid = f"{repo}#{pr['number']}:{kind}:{source_id}" + (f":{part}" if part is not None else "")
    return {
        "id": fid,
        "repo": repo,
        "pr": pr["number"],
        "pr_state": pr.get("state"),
        "pr_url": pr.get("url"),
        "kind": kind,
        "source_id": source_id,
        "url": url,
        "author": author,
        "provider": provider_of(author),
        "severity": severity_of(body),
        "title": title,
        "body": _clean(body),
        "path": path,
        "line": line,
        "commit": commit,
        "fingerprint": fingerprint(path, title),
    }


def _split_badged(body: str) -> list[str]:
    """A review body may carry several badged findings; one chunk per badge."""
    # Cut at the start of each badge's line, so "**<badge> Title**" stays whole.
    starts = [body.rfind("\n", 0, m.start()) + 1 for m in _BADGE.finditer(body)]
    if len(starts) <= 1:
        return [body]
    starts.append(len(body))
    return [body[a:b] for a, b in zip(starts, starts[1:])]


def _is_summary(body: str) -> bool:
    low = body.lower()
    return any(marker in low for marker in _SUMMARY_MARKERS)


def extract_findings(repo: str, pr: dict[str, Any]) -> list[dict[str, Any]]:
    """Every actionable finding on one PR node (GraphQL shape, see ``sync.PR_FIELDS``).

    * Inline review threads → one finding each (first comment = the claim;
      thread state carried as ``thread_resolved`` / ``thread_outdated``).
    * Review bodies and conversation comments → findings only when they carry
      a severity badge; a summary or "no issues" receipt is not a finding.
    """
    out: list[dict[str, Any]] = []
    for thread in (pr.get("reviewThreads") or {}).get("nodes") or []:
        comments = (thread.get("comments") or {}).get("nodes") or []
        if not comments:
            continue
        first = comments[0]
        author = (first.get("author") or {}).get("login")
        rec = _record(
            repo, pr, kind="thread", source_id=thread["id"], author=author,
            body=first.get("body") or "", url=first.get("url") or pr.get("url", ""),
            path=thread.get("path"), line=thread.get("line") or thread.get("originalLine"),
            commit=(first.get("originalCommit") or {}).get("oid"),
        )
        rec["thread_resolved"] = bool(thread.get("isResolved"))
        rec["thread_outdated"] = bool(thread.get("isOutdated"))
        rec["replies"] = len(comments) - 1
        out.append(rec)

    surfaces = [("review", n) for n in (pr.get("reviews") or {}).get("nodes") or []]
    surfaces += [("comment", n) for n in (pr.get("comments") or {}).get("nodes") or []]
    for kind, node in surfaces:
        body = node.get("body") or ""
        if not _BADGE.search(body):
            continue  # summaries, receipts and chatter carry no badge
        chunks = _split_badged(body)
        for i, chunk in enumerate(chunks):
            if len(chunks) == 1 and _is_summary(chunk) and not _BOLD.search(_BADGE.sub("", chunk)):
                continue
            out.append(_record(
                repo, pr, kind=kind, source_id=node["id"],
                author=(node.get("author") or {}).get("login"), body=chunk,
                url=node.get("url") or pr.get("url", ""),
                commit=(node.get("commit") or {}).get("oid"),
                part=i if len(chunks) > 1 else None,
            ))
    return out
