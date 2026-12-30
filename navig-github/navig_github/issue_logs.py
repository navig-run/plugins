"""Archive the debug logs people link from GitHub issues, before the paste links expire.

Bug reports carry their logs as links: a paste service (dpaste, paste.rs, pastebin) that
deletes the text after a while, or a file dropped into the issue. This module finds those
links in an issue thread, downloads each one and saves it next to the thread as markdown, so
a log outlives its paste.

* Paste hosts are asked one request at a time per host (dpaste's Terms of Service allow one
  per second). Back to back, the third request came back HTTP 429 and a live log read as
  missing.
* A 429 is retried exactly once; every other status is reported as it is (404 / 410 mean the
  paste expired).
* Files are written atomically and an existing file is kept unless ``force``, so re-running is
  cheap and never truncates a log that already arrived.

Everything that touches the network or the clock is injected, so it is tested offline.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

USER_AGENT = "navig-github-issue-logs"

POLITE_GAP_S = 1.1
RATE_LIMIT_RETRY_S = 2.5
DOWNLOAD_TIMEOUT_S = 30
MAX_LOG_BYTES = 25 * 1024 * 1024

POLITE_HOSTS = frozenset({
    "dpaste.com", "www.dpaste.com",
    "paste.rs",
    "pastebin.com", "www.pastebin.com",
})

# Statuses that mean "this paste is gone", not "something went wrong".
EXPIRED_STATUSES = frozenset({404, 410})


@dataclass(frozen=True)
class LogLink:
    url: str    # as written in the issue
    raw: str    # where the plain text lives
    name: str   # file name in the archive (no separators — every pattern below excludes them)


@dataclass
class FetchResult:
    ok: bool
    status: int = 0
    data: bytes = b""
    error: str = ""


@dataclass
class LinkOutcome:
    issue: int
    url: str
    file: str
    state: str          # saved | kept | expired | failed
    detail: str = ""
    size: int = 0


@dataclass
class ArchiveStats:
    scanned: int = 0
    with_logs: int = 0
    outcomes: list[LinkOutcome] = field(default_factory=list)

    def count(self, state: str) -> int:
        return sum(1 for o in self.outcomes if o.state == state)

    def as_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "with_logs": self.with_logs,
            "saved": self.count("saved"),
            "kept": self.count("kept"),
            "expired": self.count("expired"),
            "failed": self.count("failed"),
            "links": [o.__dict__ for o in self.outcomes],
        }


_DPASTE = re.compile(r"https?://(?:www\.)?dpaste\.com/([A-Za-z0-9]{4,})(?:\.txt)?\b")
_PASTE_RS = re.compile(r"https?://paste\.rs/([A-Za-z0-9]{3,})(?:\.\w+)?\b")
_PASTEBIN = re.compile(r"https?://pastebin\.com/(?:raw/)?([A-Za-z0-9]{6,})\b")
# Files dropped into an issue: github.com/user-attachments/files/<id>/<name> (and the older
# github.com/<owner>/<repo>/files/<id>/<name>).
_ATTACHMENT = re.compile(
    r"https://github\.com/(?:user-attachments/files|[\w.-]+/[\w.-]+/files)/(\d+)/([\w.\-]+\.(?:log|txt|zip))\b",
    re.IGNORECASE,
)


def extract_log_links(text: str | None) -> list[LogLink]:
    """Downloadable log links in ``text``, unique by raw URL, in order of appearance."""
    found: dict[str, LogLink] = {}
    src = text or ""

    def add(url: str, raw: str, name: str) -> None:
        found.setdefault(raw, LogLink(url, raw, name))

    matches: list[tuple[int, str, str, str]] = []
    for m in _DPASTE.finditer(src):
        matches.append((m.start(), m.group(0), f"https://dpaste.com/{m.group(1)}.txt", f"dpaste-{m.group(1)}.txt"))
    for m in _PASTE_RS.finditer(src):
        matches.append((m.start(), m.group(0), f"https://paste.rs/{m.group(1)}", f"paste-rs-{m.group(1)}.txt"))
    for m in _PASTEBIN.finditer(src):
        matches.append((m.start(), m.group(0), f"https://pastebin.com/raw/{m.group(1)}", f"pastebin-{m.group(1)}.txt"))
    for m in _ATTACHMENT.finditer(src):
        matches.append((m.start(), m.group(0), m.group(0), f"attachment-{m.group(1)}-{m.group(2)}"))

    for _, url, raw, name in sorted(matches, key=lambda t: t[0]):
        add(url, raw, name)
    return list(found.values())


class Throttle:
    """At most one request per ``gap`` seconds to each polite host; other hosts are not held."""

    def __init__(self, gap: float = POLITE_GAP_S, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.gap = gap
        self._clock = clock
        self._sleep = sleep
        self._last: dict[str, float] = {}

    def wait_time(self, host: str) -> float:
        if host not in POLITE_HOSTS or host not in self._last:
            return 0.0
        return max(0.0, self.gap - (self._clock() - self._last[host]))

    def before(self, host: str) -> None:
        delay = self.wait_time(host)
        if delay > 0:
            self._sleep(delay)

    def after(self, host: str) -> None:
        self._last[host] = self._clock()

    def pause(self, seconds: float) -> None:
        self._sleep(seconds)


Fetcher = Callable[[str], FetchResult]


def system_fetcher(*, max_bytes: int = MAX_LOG_BYTES) -> Fetcher:
    """GET a URL as bytes, following redirects; never raises — failures come back as results.

    Uses the stdlib TLS context on purpose, not ``requests``: dpaste.com serves an incomplete
    certificate chain. The OS trust store (what ``ssl.create_default_context`` loads on Windows,
    and what browsers and curl use) completes it; certifi's bundle does not, and every dpaste
    download failed with SSLError (measured 2026-12-13).
    """
    import ssl  # noqa: PLC0415 — lazy, keeps `navig github --help` fast
    import urllib.error  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

    context = ssl.create_default_context()
    too_big = f"larger than {max_bytes // (1024 * 1024)} MB"

    def fetch(url: str) -> FetchResult:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT_S, context=context) as resp:
                data = resp.read(max_bytes + 1)
                if len(data) > max_bytes:
                    return FetchResult(False, resp.status, error=too_big)
                return FetchResult(True, resp.status, data)
        except urllib.error.HTTPError as exc:
            return FetchResult(False, exc.code)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", None)
            return FetchResult(False, 0, error=type(reason).__name__ if isinstance(reason, BaseException) else type(exc).__name__)

    return fetch


def download(url: str, fetch: Fetcher, throttle: Throttle) -> FetchResult:
    """Fetch ``url`` politely: wait out the host gap, and retry a 429 once after a backoff."""
    from urllib.parse import urlsplit  # noqa: PLC0415

    host = urlsplit(url).hostname or ""
    for attempt in range(2):
        throttle.before(host)
        result = fetch(url)
        throttle.after(host)
        if result.status == 429 and attempt == 0:
            throttle.pause(RATE_LIMIT_RETRY_S)
            continue
        return result
    return result  # the second 429 is reported as-is


def thread_markdown(issue: dict[str, Any], comments: Iterable[dict[str, Any]]) -> str:
    """The issue and its comments as one markdown document."""
    def who(item: dict[str, Any]) -> str:
        return (item.get("user") or {}).get("login") or "?"

    lines = [
        f"# #{issue.get('number')} {issue.get('title', '')}",
        "",
        f"{issue.get('html_url', '')} · {issue.get('state', '')} · @{who(issue)} · {issue.get('created_at', '')}",
        "",
        issue.get("body") or "",
    ]
    for c in comments:
        lines += ["", "---", f"**@{who(c)}** · {c.get('created_at', '')}", "", c.get("body") or ""]
    return "\n".join(lines) + "\n"


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)


def archive_issue(issue: dict[str, Any], comments: list[dict[str, Any]], out: Path, *,
                  fetch: Fetcher, throttle: Throttle, force: bool = False,
                  stats: ArchiveStats | None = None) -> ArchiveStats:
    """Save one issue's thread and every log it links into ``out/<number>/``."""
    stats = stats if stats is not None else ArchiveStats()
    stats.scanned += 1
    text = "\n".join([issue.get("body") or "", *(c.get("body") or "" for c in comments)])
    links = extract_log_links(text)
    if not links:
        return stats
    stats.with_logs += 1

    number = int(issue["number"])
    folder = out / str(number)
    folder.mkdir(parents=True, exist_ok=True)
    _write_atomic(folder / "issue.md", thread_markdown(issue, comments).encode("utf-8"))

    for link in links:
        target = folder / link.name
        if target.exists() and not force:
            stats.outcomes.append(LinkOutcome(number, link.url, str(target), "kept", size=target.stat().st_size))
            continue
        result = download(link.raw, fetch, throttle)
        if result.ok:
            _write_atomic(target, result.data)
            stats.outcomes.append(LinkOutcome(number, link.url, str(target), "saved", size=len(result.data)))
        elif result.status in EXPIRED_STATUSES:
            stats.outcomes.append(LinkOutcome(number, link.url, str(target), "expired", f"HTTP {result.status}"))
        else:
            detail = result.error or f"HTTP {result.status}"
            stats.outcomes.append(LinkOutcome(number, link.url, str(target), "failed", detail))
    return stats


# --- GitHub REST ------------------------------------------------------------------------------

Getter = Callable[[str, dict[str, Any] | None], Any]


class GitHubError(Exception):
    pass


def requests_getter(token: str | None, api_url: str = "https://api.github.com") -> Getter:
    """GET a GitHub REST path as parsed JSON (raises GitHubError on any non-200)."""
    import requests  # noqa: PLC0415

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    if token:
        session.headers["Authorization"] = f"Bearer {token}"

    def get(path: str, params: dict[str, Any] | None = None) -> Any:
        try:
            resp = session.get(f"{api_url.rstrip('/')}{path}", params=params, timeout=60)
        except requests.RequestException as exc:
            raise GitHubError(type(exc).__name__) from exc
        if resp.status_code == 401:
            raise GitHubError("bad credentials (401) — set a token: navig github token set")
        if resp.status_code == 404:
            raise GitHubError(f"not found (404): {path}")
        if resp.status_code != 200:
            raise GitHubError(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    return get


def list_issues(get: Getter, repo: str, *, state: str = "open", numbers: Iterable[int] = ()) -> list[dict[str, Any]]:
    """Issues to scan: the given numbers, or every issue in ``state`` (pull requests excluded)."""
    wanted = list(numbers)
    if wanted:
        return [get(f"/repos/{repo}/issues/{n}", None) for n in wanted]
    issues: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = get(f"/repos/{repo}/issues", {"state": state, "per_page": 100, "page": page})
        if not batch:
            break
        issues += [i for i in batch if "pull_request" not in i]
        if len(batch) < 100:
            break
        page += 1
    return issues


def list_comments(get: Getter, repo: str, issue: dict[str, Any]) -> list[dict[str, Any]]:
    if not issue.get("comments"):
        return []
    comments: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = get(f"/repos/{repo}/issues/{issue['number']}/comments", {"per_page": 100, "page": page})
        comments += batch or []
        if not batch or len(batch) < 100:
            return comments
        page += 1
