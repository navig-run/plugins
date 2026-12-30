"""Import every PR's review surfaces into the ledger over GitHub GraphQL.

* **Full** (`full=True`, or no checkpoint yet): walks every PR oldest-first and
  persists the page cursor after each page, so an interrupted import resumes
  where it stopped instead of starting over.
* **Incremental**: walks PRs most-recently-updated first and stops once it
  passes the last sync (minus an overlap window). A new review or reply on an
  old, merged PR bumps that PR's ``updatedAt``, so late reviews are not missed.

Nested connections are paged too: a PR with more threads than one page holds
is completed with follow-up queries, never silently truncated.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .extract import extract_findings
from .ledger import Ledger

_log = logging.getLogger(__name__)

Transport = Callable[[str, dict[str, Any]], dict[str, Any]]

PAGE_SIZE = 40
THREAD_PAGE = 60
OVERLAP = timedelta(hours=1)
MAX_ATTEMPTS = 5
RATE_FLOOR = 50  # pause for the reset when fewer points than this remain

_THREADS = """reviewThreads(first:%d%s){
  totalCount pageInfo{hasNextPage endCursor}
  nodes{ id isResolved isOutdated path line originalLine
    comments(first:20){nodes{ id author{login} body url createdAt originalCommit{oid} }} }
}"""

PR_FIELDS = """
  number title state url updatedAt mergedAt
  reviews(first:50){nodes{ id author{login} body url submittedAt commit{oid} }}
  comments(first:50){nodes{ id author{login} body url createdAt }}
  %s
""" % (_THREADS % (THREAD_PAGE, ""))

_PRS_QUERY = """
query($owner:String!,$name:String!,$cursor:String,$field:IssueOrderField!,$dir:OrderDirection!){
  repository(owner:$owner,name:$name){
    pullRequests(first:%d, after:$cursor, states:[OPEN,CLOSED,MERGED], orderBy:{field:$field,direction:$dir}){
      totalCount pageInfo{hasNextPage endCursor}
      nodes{ %s }
    }
  }
  rateLimit{ remaining resetAt }
}""" % (PAGE_SIZE, PR_FIELDS)

_MORE_THREADS_QUERY = """
query($owner:String!,$name:String!,$number:Int!,$cursor:String){
  repository(owner:$owner,name:$name){ pullRequest(number:$number){ %s } }
  rateLimit{ remaining resetAt }
}""" % (_THREADS % (THREAD_PAGE, ", after:$cursor"))


class SyncError(Exception):
    pass


@dataclass
class SyncStats:
    mode: str
    pages: int = 0
    prs_seen: int = 0
    total_prs: int | None = None
    new: int = 0
    updated: int = 0
    complete: bool = False
    pr_numbers: list[int] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        nums = d.pop("pr_numbers")
        d["pr_range"] = [min(nums), max(nums)] if nums else None
        return d


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


class _Caller:
    """Retries transient failures and waits out the rate limit."""

    def __init__(self, transport: Transport, sleep: Callable[[float], None]) -> None:
        self.transport = transport
        self.sleep = sleep

    def __call__(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        last: Exception | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                payload = self.transport(query, variables)
            except Exception as exc:  # noqa: BLE001 — any transport failure is retryable here
                last = exc
                self.sleep(min(60.0, 2.0 * 2 ** attempt))
                continue
            errors = payload.get("errors")
            if errors:
                msg = "; ".join(str(e.get("message", e)) for e in errors)
                if "rate limit" in msg.lower():
                    last = SyncError(msg)
                    self.sleep(60.0)
                    continue
                raise SyncError(f"GraphQL error: {msg}")
            data = payload.get("data") or {}
            rl = data.get("rateLimit") or {}
            if rl.get("remaining") is not None and rl["remaining"] < RATE_FLOOR and rl.get("resetAt"):
                wait = (_parse(rl["resetAt"]) - _now()).total_seconds()
                self.sleep(max(1.0, min(wait, 3600.0)))
            return data
        raise SyncError(f"GitHub request failed after {MAX_ATTEMPTS} attempts: {last}")


def _complete_threads(call: _Caller, owner: str, name: str, pr: dict[str, Any]) -> None:
    threads = pr.get("reviewThreads") or {}
    info = threads.get("pageInfo") or {}
    while info.get("hasNextPage"):
        data = call(_MORE_THREADS_QUERY, {"owner": owner, "name": name, "number": pr["number"],
                                          "cursor": info.get("endCursor")})
        more = ((data.get("repository") or {}).get("pullRequest") or {}).get("reviewThreads") or {}
        threads.setdefault("nodes", []).extend(more.get("nodes") or [])
        info = more.get("pageInfo") or {}


def sync(ledger: Ledger, transport: Transport, *, full: bool = False,
         sleep: Callable[[float], None] = time.sleep, max_pages: int | None = None,
         on_page: Callable[[SyncStats], None] | None = None) -> SyncStats:
    owner, _, name = ledger.repo.partition("/")
    if not owner or not name:
        raise SyncError(f"repo must be owner/name, got {ledger.repo!r}")
    call = _Caller(transport, sleep)
    cp = ledger.checkpoint
    started = _now().isoformat()

    incremental = not full and cp.get("full_complete") and cp.get("last_sync")
    stats = SyncStats(mode="incremental" if incremental else "full")
    if incremental:
        since = _parse(cp["last_sync"]) - OVERLAP
        cursor, order = None, ("UPDATED_AT", "DESC")
    else:
        since = None
        # Resume an interrupted full import from its saved cursor.
        cursor = None if full and cp.get("full_complete") else cp.get("full_cursor")
        if full and cp.get("full_complete"):
            cp.pop("full_cursor", None)
        order = ("CREATED_AT", "ASC")

    while True:
        data = call(_PRS_QUERY, {"owner": owner, "name": name, "cursor": cursor,
                                 "field": order[0], "dir": order[1]})
        conn = (data.get("repository") or {}).get("pullRequests")
        if conn is None:
            raise SyncError(f"repository {ledger.repo} not found or not readable with this token")
        stats.pages += 1
        stats.total_prs = conn.get("totalCount")
        stop = False
        for pr in conn.get("nodes") or []:
            if since is not None and _parse(pr["updatedAt"]) < since:
                stop = True
                break
            _complete_threads(call, owner, name, pr)
            for rec in extract_findings(ledger.repo, pr):
                outcome = ledger.upsert(rec)
                stats.new += outcome == "new"
                stats.updated += outcome == "updated"
            stats.prs_seen += 1
            stats.pr_numbers.append(pr["number"])
        info = conn.get("pageInfo") or {}
        cursor = info.get("endCursor")
        if not incremental:
            cp["full_cursor"] = cursor
        ledger.save()  # checkpoint every page: an interrupted run resumes here
        if on_page:
            on_page(stats)
        if stop or not info.get("hasNextPage"):
            stats.complete = True
            break
        if max_pages is not None and stats.pages >= max_pages:
            break

    if stats.complete:
        if not incremental:
            cp["full_complete"] = True
            cp.pop("full_cursor", None)
        cp["total_prs"] = stats.total_prs
        cp["last_sync"] = started
        cp["last_mode"] = stats.mode
        ledger.save()
    return stats


def requests_transport(token: str | None, api_url: str = "https://api.github.com") -> Transport:
    import requests  # noqa: PLC0415 — lazy, keeps `navig github --help` fast

    session = requests.Session()
    session.headers.update({"User-Agent": "navig-github", "Accept": "application/vnd.github+json"})
    if token:
        session.headers["Authorization"] = f"bearer {token}"

    def post(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        resp = session.post(f"{api_url.rstrip('/')}/graphql", json={"query": query, "variables": variables},
                            timeout=60)
        if resp.status_code in (502, 503, 504) or resp.status_code == 403 and "rate" in resp.text.lower():
            raise SyncError(f"HTTP {resp.status_code}")
        if resp.status_code == 401:
            return {"errors": [{"message": "bad credentials (401) — set a token: navig github token set"}]}
        resp.raise_for_status()
        return resp.json()

    return post
