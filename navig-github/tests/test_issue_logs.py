"""navig github issue-logs — offline: links, throttle, retry, archive layout, CLI wiring.

The canonical issue body is the one the screensavers' in-app "Report a bug" button writes
(cybesis/screensavers#19). The throttle tests pin the defect that motivated it: three dpaste
fetches back to back, the third came back 429 and a live log read as missing.
"""

from __future__ import annotations

import json

import pytest
from navig_github.issue_logs import (
    ArchiveStats,
    FetchResult,
    Throttle,
    archive_issue,
    download,
    extract_log_links,
    list_comments,
    list_issues,
    thread_markdown,
)

ISSUE_19 = "Digital Rain v1.0.696\nScreensaver: digital-rain\n\nDebug log: https://dpaste.com/3FB5JUDJ2\n\n### What happened?"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(round(seconds, 3))
        self.now += seconds


def _throttle(fc: FakeClock) -> Throttle:
    return Throttle(clock=fc.clock, sleep=fc.sleep)


# --- links ------------------------------------------------------------------------------------

def test_finds_the_dpaste_link_the_bug_report_writes():
    (link,) = extract_log_links(ISSUE_19)
    assert (link.url, link.raw, link.name) == (
        "https://dpaste.com/3FB5JUDJ2", "https://dpaste.com/3FB5JUDJ2.txt", "dpaste-3FB5JUDJ2.txt")


def test_normalises_and_deduplicates():
    links = extract_log_links("https://dpaste.com/ABCD1234.txt and again https://dpaste.com/ABCD1234")
    assert [link.raw for link in links] == ["https://dpaste.com/ABCD1234.txt"]


def test_every_host_in_order_of_appearance():
    text = "\n".join([
        "file https://github.com/user-attachments/files/17345678/debug.log",
        "Debug log: https://paste.rs/Xy9",
        "see https://pastebin.com/AbC123xy",
    ])
    assert [(link.raw, link.name) for link in extract_log_links(text)] == [
        ("https://github.com/user-attachments/files/17345678/debug.log", "attachment-17345678-debug.log"),
        ("https://paste.rs/Xy9", "paste-rs-Xy9.txt"),
        ("https://pastebin.com/raw/AbC123xy", "pastebin-AbC123xy.txt"),
    ]


def test_ignores_threads_without_logs():
    assert extract_log_links("Works here. https://github.com/cybesis/screensavers") == []
    assert extract_log_links(None) == []


def test_archive_names_never_carry_a_path():
    links = extract_log_links("https://github.com/o/r/files/1/..%2F..%2Fx.log https://github.com/user-attachments/files/2/a.b-c.txt")
    assert links
    assert links[-1].name == "attachment-2-a.b-c.txt"
    for link in links:
        assert "/" not in link.name and "\\" not in link.name


# --- throttle + retry -------------------------------------------------------------------------

def test_paste_hosts_get_one_request_per_gap():
    fc = FakeClock()
    t = _throttle(fc)
    assert t.wait_time("dpaste.com") == 0          # first request goes now
    t.after("dpaste.com")
    assert t.wait_time("dpaste.com") == pytest.approx(1.1)
    fc.now += 0.6
    assert t.wait_time("dpaste.com") == pytest.approx(0.5)
    fc.now += 0.6
    assert t.wait_time("dpaste.com") == 0


def test_github_is_not_throttled():
    fc = FakeClock()
    t = _throttle(fc)
    t.after("github.com")
    assert t.wait_time("github.com") == 0


def test_three_dpaste_fetches_never_burst():
    fc = FakeClock()
    t = _throttle(fc)
    stamps: list[float] = []

    def fetch(url: str) -> FetchResult:
        stamps.append(fc.now)
        return FetchResult(True, 200, b"log")

    for n in range(3):
        download(f"https://dpaste.com/AAAA000{n}.txt", fetch, t)
    assert all(b - a >= 1.1 - 1e-9 for a, b in zip(stamps, stamps[1:]))


def test_a_429_is_retried_once_then_returns_the_log():
    fc = FakeClock()
    t = _throttle(fc)
    answers = [FetchResult(False, 429), FetchResult(True, 200, b"the debug log")]
    calls: list[str] = []

    def fetch(url: str) -> FetchResult:
        calls.append(url)
        return answers.pop(0)

    res = download("https://dpaste.com/AAA111222.txt", fetch, t)
    assert res.ok and res.data == b"the debug log"
    assert len(calls) == 2
    assert fc.slept == [2.5]        # the backoff already outlasts the host gap: no second wait


def test_a_second_429_and_an_expired_paste_are_reported_not_retried():
    fc = FakeClock()
    t = _throttle(fc)
    calls = 0

    def always(status):
        def fetch(url: str) -> FetchResult:
            nonlocal calls
            calls += 1
            return FetchResult(False, status)
        return fetch

    assert download("https://dpaste.com/X1234567.txt", always(429), t).status == 429
    assert calls == 2
    calls = 0
    assert download("https://dpaste.com/Y1234567.txt", always(404), t).status == 404
    assert calls == 1


# --- archive ------------------------------------------------------------------------------------

def _issue(number=19, body=ISSUE_19, comments=0):
    return {"number": number, "title": "ESC only", "state": "open", "body": body, "comments": comments,
            "html_url": f"https://github.com/o/r/issues/{number}", "user": {"login": "reporter"},
            "created_at": "2026-10-23T02:59:45Z"}


def test_archive_saves_thread_and_log_then_keeps_it(tmp_path):
    fc = FakeClock()
    fetched: list[str] = []

    def fetch(url: str) -> FetchResult:
        fetched.append(url)
        return FetchResult(True, 200, b"line 1\nline 2\n")

    stats = archive_issue(_issue(), [], tmp_path, fetch=fetch, throttle=_throttle(fc))
    log = tmp_path / "19" / "dpaste-3FB5JUDJ2.txt"
    assert log.read_bytes() == b"line 1\nline 2\n"
    assert "# #19 ESC only" in (tmp_path / "19" / "issue.md").read_text(encoding="utf-8")
    assert [o.state for o in stats.outcomes] == ["saved"]

    again = archive_issue(_issue(), [], tmp_path, fetch=fetch, throttle=_throttle(fc))
    assert [o.state for o in again.outcomes] == ["kept"]
    assert len(fetched) == 1                         # an archived log is never re-fetched
    assert not list(tmp_path.rglob("*.part"))


def test_a_failed_download_never_overwrites_an_archived_log(tmp_path):
    fc = FakeClock()
    (tmp_path / "19").mkdir()
    log = tmp_path / "19" / "dpaste-3FB5JUDJ2.txt"
    log.write_bytes(b"the original")

    stats = archive_issue(_issue(), [], tmp_path, force=True, throttle=_throttle(fc),
                          fetch=lambda url: FetchResult(False, 410))
    assert log.read_bytes() == b"the original"
    assert [(o.state, o.detail) for o in stats.outcomes] == [("expired", "HTTP 410")]


def test_links_in_comments_count_and_failures_are_separated(tmp_path):
    fc = FakeClock()
    comments = [{"body": "newer log https://paste.rs/Zz9", "user": {"login": "reporter"}, "created_at": "x"}]

    def fetch(url: str) -> FetchResult:
        return FetchResult(False, 0, error="ConnectionError") if "paste.rs" in url else FetchResult(True, 200, b"ok")

    stats = archive_issue(_issue(comments=1), comments, tmp_path, fetch=fetch, throttle=_throttle(fc))
    assert sorted(o.state for o in stats.outcomes) == ["failed", "saved"]
    assert stats.as_dict()["failed"] == 1
    assert "newer log" in (tmp_path / "19" / "issue.md").read_text(encoding="utf-8")


def test_an_issue_without_logs_writes_nothing(tmp_path):
    stats = archive_issue(_issue(body="no logs here"), [], tmp_path,
                          fetch=lambda u: FetchResult(True, 200), throttle=_throttle(FakeClock()))
    assert (stats.scanned, stats.with_logs) == (1, 0)
    assert not any(tmp_path.iterdir())


def test_thread_markdown_tolerates_missing_fields():
    md = thread_markdown({"number": 3}, [{"body": None}])
    assert md.startswith("# #3 ") and "@?" in md


# --- GitHub listing -------------------------------------------------------------------------------

def test_listing_pages_and_drops_pull_requests():
    pages = {1: [{"number": n} for n in range(100)] + [], 2: [{"number": 200}, {"number": 201, "pull_request": {}}]}
    pages[1][5] = {"number": 5, "pull_request": {}}
    seen: list[tuple[str, dict]] = []

    def get(path, params=None):
        seen.append((path, params))
        return pages.get(params["page"], [])

    issues = list_issues(get, "o/r", state="all")
    assert [i["number"] for i in issues][-1] == 200
    assert all("pull_request" not in i for i in issues)
    assert {p["state"] for _, p in seen} == {"all"}


def test_listing_by_number_and_comments_only_when_present():
    calls: list[str] = []

    def get(path, params=None):
        calls.append(path)
        return {"number": 19, "comments": 0} if path.endswith("/19") else []

    (issue,) = list_issues(get, "o/r", numbers=[19])
    assert list_comments(get, "o/r", issue) == []
    assert calls == ["/repos/o/r/issues/19"]


# --- CLI wiring -----------------------------------------------------------------------------------

def test_command_is_mounted_and_reports_json(tmp_path, monkeypatch):
    from navig_github.commands import issue_logs as cmd_mod
    from navig_github.commands.github import github_app
    from typer.testing import CliRunner

    import navig_github.issue_logs as lib

    monkeypatch.setattr(lib, "requests_getter", lambda token: (
        lambda path, params=None: [_issue()] if params else _issue()))
    monkeypatch.setattr(lib, "system_fetcher", lambda: (lambda url: FetchResult(True, 200, b"log")))
    monkeypatch.setattr(lib.Throttle, "before", lambda self, host: None)
    monkeypatch.setattr("navig_github.commands.github._resolve_github_token", lambda: None)
    assert cmd_mod.issue_logs  # imported for its side effect of registration

    res = CliRunner().invoke(github_app, ["issue-logs", "--repo", "o/r", "--out", str(tmp_path), "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output[res.output.index("{"):])
    assert (payload["repo"], payload["saved"], payload["failed"]) == ("o/r", 1, 0)
    assert (tmp_path / "19" / "dpaste-3FB5JUDJ2.txt").read_bytes() == b"log"


def test_system_fetcher_maps_status_follows_redirects_and_caps_size():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from navig_github.issue_logs import system_fetcher

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 — http.server API
            if self.path == "/moved":
                self.send_response(302)
                self.send_header("Location", "/log")
                self.end_headers()
                return
            body = {"/log": b"the log", "/big": b"x" * 2048}.get(self.path)
            self.send_response(200 if body else 410)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        fetch = system_fetcher(max_bytes=1024)
        assert fetch(f"{base}/moved") == FetchResult(True, 200, b"the log")
        assert fetch(f"{base}/gone").status == 410
        big = fetch(f"{base}/big")
        assert not big.ok and "larger than" in big.error
        dead = fetch("http://127.0.0.1:1/")                 # nothing listens on port 1
        assert not dead.ok and dead.status == 0 and dead.error
    finally:
        server.shutdown()


def test_stats_counts_are_consistent():
    s = ArchiveStats()
    assert s.as_dict()["saved"] == 0 and s.as_dict()["links"] == []
