"""Review-debt ledger: extraction, sync (paging/resume/incremental), verdicts, CLI gate.

Every GitHub call goes through a fake transport — nothing touches a real repository.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_github.reviews import extract, sync as sync_mod
from navig_github.reviews.ledger import Ledger, LedgerError
from navig_github.reviews.sync import SyncError, sync

REPO = "acme/widgets"
BADGE = "<sub><sub>![{sev} Badge](https://img.shields.io/badge/{sev}-orange?style=flat)</sub></sub>"


def codex_body(sev: str, title: str, text: str = "Explanation.") -> str:
    return f"**{BADGE.format(sev=sev)}  {title}**\n\n{text}\n\nUseful? React with 👍 / 👎."


def thread(tid: str, body: str, *, path="src/app.py", line=10, resolved=False,
           author="chatgpt-codex-connector") -> dict:
    return {"id": tid, "isResolved": resolved, "isOutdated": False, "path": path, "line": line,
            "originalLine": line,
            "comments": {"nodes": [{"id": f"c-{tid}", "author": {"login": author}, "body": body,
                                    "url": f"https://github.com/{REPO}/pull/1#r-{tid}",
                                    "originalCommit": {"oid": "abc123"}}]}}


def pr(number: int, threads=(), *, reviews=(), comments=(), updated="2026-01-01T00:00:00Z",
       more_threads=False) -> dict:
    return {"number": number, "title": f"PR {number}", "state": "MERGED", "url": f"https://x/{number}",
            "updatedAt": updated, "mergedAt": updated,
            "reviews": {"nodes": list(reviews)}, "comments": {"nodes": list(comments)},
            "reviewThreads": {"totalCount": len(threads) + (1 if more_threads else 0),
                              "pageInfo": {"hasNextPage": more_threads, "endCursor": "t1" if more_threads else None},
                              "nodes": list(threads)}}


class FakeGitHub:
    """Serves pages of PRs by cursor; can fail on chosen calls."""

    def __init__(self, pages: list[list[dict]], extra_threads: dict[int, list[dict]] | None = None,
                 fail_on: set[int] | None = None, remaining: int = 5000) -> None:
        self.pages = pages
        self.extra_threads = extra_threads or {}
        self.fail_on = fail_on or set()
        self.remaining = remaining
        self.calls: list[dict] = []

    def __call__(self, query: str, variables: dict) -> dict:
        self.calls.append(variables)
        n = len(self.calls)
        if n in self.fail_on:
            raise ConnectionError(f"boom on call {n}")
        rl = {"remaining": self.remaining, "resetAt": "2026-01-01T00:00:00Z"}
        if "number" in variables:
            return {"data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": self.extra_threads.get(variables["number"], [])}}}, "rateLimit": rl}}
        idx = 0 if variables.get("cursor") is None else int(variables["cursor"])
        has_next = idx + 1 < len(self.pages)
        return {"data": {"repository": {"pullRequests": {
            "totalCount": sum(len(p) for p in self.pages),
            "pageInfo": {"hasNextPage": has_next, "endCursor": str(idx + 1)},
            "nodes": self.pages[idx]}}, "rateLimit": rl}}


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "ledger.json", REPO)


def no_sleep(_s: float) -> None:
    pass


# -- extraction ---------------------------------------------------------------

def test_thread_finding_carries_severity_title_provider_and_source():
    p = pr(7, [thread("T1", codex_body("P1", "Reject null for non-nullable args"))])
    (f,) = extract.extract_findings(REPO, p)
    assert f["severity"] == "P1"
    assert f["title"] == "Reject null for non-nullable args"
    assert f["provider"] == "codex"
    assert f["url"].endswith("#r-T1") and f["source_id"] == "T1"
    assert f["path"] == "src/app.py" and f["commit"] == "abc123"
    assert "Useful?" not in f["body"]


def test_copilot_thread_without_severity_is_still_a_finding():
    p = pr(8, [thread("T2", "This loop never terminates when x is empty.", author="copilot-pull-request-reviewer")])
    (f,) = extract.extract_findings(REPO, p)
    assert f["provider"] == "copilot" and f["severity"] is None


def test_review_body_with_several_badged_findings_splits_into_each():
    body = "Codex Review: suggestions\n\n" + codex_body("P1", "First bug") + "\n" + codex_body("P2", "Second bug")
    p = pr(9, reviews=[{"id": "R1", "author": {"login": "chatgpt-codex-connector"}, "body": body,
                        "url": "https://x/r1", "commit": {"oid": "d"}}])
    found = extract.extract_findings(REPO, p)
    assert [(f["severity"], f["title"]) for f in found] == [("P1", "First bug"), ("P2", "Second bug")]
    assert len({f["id"] for f in found}) == 2


def test_summary_and_no_issue_receipts_are_not_findings():
    p = pr(10, reviews=[{"id": "R2", "author": {"login": "chatgpt-codex-connector"},
                         "body": "### 💡 Codex Review\n\nHere are some automated review suggestions.",
                         "url": "u", "commit": None}],
           comments=[{"id": "C1", "author": {"login": "chatgpt-codex-connector"},
                      "body": "Codex Review: Didn't find any major issues. 🎉", "url": "u"}])
    assert extract.extract_findings(REPO, p) == []


def test_same_defect_on_two_prs_shares_a_fingerprint(ledger):
    body = codex_body("P2", "Use a Windows-capable browser opener")
    for rec in extract.extract_findings(REPO, pr(1, [thread("A", body, path="core/os_cmd.py")])) + \
            extract.extract_findings(REPO, pr(2, [thread("B", body, path="core/os_cmd.py")])):
        ledger.upsert(rec)
    groups = ledger.duplicate_groups()
    assert len(groups) == 1 and len(next(iter(groups.values()))) == 2


# -- sync ---------------------------------------------------------------------

def three_pages():
    return [[pr(1, [thread("A", codex_body("P1", "a"))])],
            [pr(2, [thread("B", codex_body("P2", "b"))])],
            [pr(3, [thread("C", codex_body("P1", "c"))])]]


def test_full_import_walks_every_page(ledger):
    gh = FakeGitHub(three_pages())
    st = sync(ledger, gh, sleep=no_sleep)
    assert st.complete and st.pages == 3 and st.prs_seen == 3 and st.new == 3
    assert ledger.checkpoint["full_complete"] is True and ledger.checkpoint["total_prs"] == 3
    # persisted: a fresh Ledger reads it back
    assert len(Ledger(ledger.path, REPO).findings) == 3


def test_interrupted_import_resumes_from_saved_cursor(ledger):
    gh = FakeGitHub(three_pages(), fail_on={2, 3, 4, 5, 6})  # page 2 fails every retry
    with pytest.raises(SyncError):
        sync(ledger, gh, sleep=no_sleep)
    reloaded = Ledger(ledger.path, REPO)
    assert len(reloaded.findings) == 1 and reloaded.checkpoint["full_cursor"] == "1"
    gh2 = FakeGitHub(three_pages())
    st = sync(reloaded, gh2, sleep=no_sleep)
    assert gh2.calls[0]["cursor"] == "1"  # resumed, did not restart
    assert st.complete and len(reloaded.findings) == 3


def test_transient_failure_is_retried(ledger):
    gh = FakeGitHub(three_pages(), fail_on={1})
    slept = []
    st = sync(ledger, gh, sleep=slept.append)
    assert st.complete and slept and len(ledger.findings) == 3


def test_low_rate_limit_waits_for_reset(ledger):
    gh = FakeGitHub([[pr(1)]], remaining=3)
    slept = []
    sync(ledger, gh, sleep=slept.append)
    assert slept, "should pause when the rate limit is nearly exhausted"


def test_thread_overflow_is_paged_not_truncated(ledger):
    page = [[pr(5, [thread("A", codex_body("P1", "a"))], more_threads=True)]]
    gh = FakeGitHub(page, extra_threads={5: [thread("Z", codex_body("P1", "z"))]})
    sync(ledger, gh, sleep=no_sleep)
    assert {f["source_id"] for f in ledger.findings.values()} == {"A", "Z"}


def test_incremental_catches_late_review_on_closed_pr_and_stops_early(ledger):
    sync(ledger, FakeGitHub(three_pages()), sleep=no_sleep)
    ledger.checkpoint["last_sync"] = "2026-03-01T00:00:00Z"
    # PR 1 (old, merged) got a new review after the last sync → its updatedAt moved.
    late = pr(1, [thread("A", codex_body("P1", "a")), thread("L", codex_body("P1", "late"))],
              updated="2026-03-05T00:00:00Z")
    stale = pr(2, updated="2026-01-01T00:00:00Z")
    gh = FakeGitHub([[late, stale], [pr(3)]])
    st = sync(ledger, gh, sleep=no_sleep)
    assert st.mode == "incremental" and st.new == 1 and st.pages == 1
    assert gh.calls[0]["field"] == "UPDATED_AT"


def test_rescan_is_idempotent_and_keeps_verdicts(ledger):
    sync(ledger, FakeGitHub(three_pages()), sleep=no_sleep)
    fid = next(iter(ledger.findings))
    ledger.set_verdict(fid, "already_fixed", evidence="fixed in deadbeef")
    ledger.save()
    st = sync(ledger, FakeGitHub(three_pages()), full=True, sleep=no_sleep)
    assert st.new == 0 and st.updated == 0
    assert ledger.findings[fid]["status"] == "already_fixed"


def test_resolved_flag_is_recorded_but_is_not_a_verdict(ledger):
    sync(ledger, FakeGitHub([[pr(1, [thread("A", codex_body("P1", "a"), resolved=True)])]]), sleep=no_sleep)
    (f,) = ledger.findings.values()
    assert f["thread_resolved"] is True and f["status"] == "new"


# -- verdicts -----------------------------------------------------------------

def test_fixed_finding_present_again_becomes_reopened(ledger):
    for rec in extract.extract_findings(REPO, pr(1, [thread("A", codex_body("P1", "a"))])):
        ledger.upsert(rec)
    fid = next(iter(ledger.findings))
    ledger.set_verdict(fid, "verified_fixed", evidence="test x")
    ledger.set_verdict(fid, "confirmed_open", evidence="regressed in y")
    assert ledger.findings[fid]["status"] == "reopened"
    assert [h["to"] for h in ledger.findings[fid]["history"]] == ["verified_fixed", "reopened"]


def test_unknown_status_rejected(ledger):
    for rec in extract.extract_findings(REPO, pr(1, [thread("A", codex_body("P1", "a"))])):
        ledger.upsert(rec)
    with pytest.raises(LedgerError):
        ledger.set_verdict(next(iter(ledger.findings)), "probably_fine")


def test_blocking_ignores_unverified_and_false_positives(ledger):
    recs = extract.extract_findings(REPO, pr(1, [thread("A", codex_body("P1", "a")),
                                                 thread("B", codex_body("P1", "b")),
                                                 thread("C", codex_body("P2", "c"))]))
    for r in recs:
        ledger.upsert(r)
    a, b, c = (r["id"] for r in recs)
    ledger.set_verdict(b, "false_positive", evidence="claim wrong")
    ledger.set_verdict(c, "confirmed_open", evidence="still there")
    assert ledger.blocking() == []  # A unverified, B refuted, C only P2
    ledger.set_verdict(a, "confirmed_open", evidence="still there")
    assert [f["id"] for f in ledger.blocking()] == [a]


def test_unreadable_newer_schema_refuses_to_load(tmp_path):
    path = tmp_path / "l.json"
    path.write_text(json.dumps({"version": 99, "findings": {}}), encoding="utf-8")
    with pytest.raises(LedgerError):
        Ledger(path, REPO)


# -- CLI ----------------------------------------------------------------------

def _cli():
    from navig_github.commands.reviews import reviews_app
    return reviews_app


def _seed(path):
    led = Ledger(path, REPO)
    for r in extract.extract_findings(REPO, pr(4, [thread("A", codex_body("P1", "a")),
                                                   thread("B", codex_body("P2", "b"))])):
        led.upsert(r)
    led.save()
    return led


def test_cli_check_gates_only_on_confirmed_open(tmp_path):
    path = tmp_path / "l.json"
    led = _seed(path)
    runner = CliRunner()
    args = ["check", "--repo", REPO, "--ledger", str(path), "--json"]
    assert runner.invoke(_cli(), args).exit_code == 0
    led.set_verdict(next(f for f in led.findings if f.endswith(":A")), "confirmed_open", evidence="x")
    led.save()
    res = runner.invoke(_cli(), args)
    assert res.exit_code == 1 and json.loads(res.stdout)["blocking"] == 1


def test_cli_import_applies_by_url_and_reports_unknown(tmp_path):
    path = tmp_path / "l.json"
    _seed(path)
    verdicts = tmp_path / "v.json"
    verdicts.write_text(json.dumps([
        {"url": f"https://github.com/{REPO}/pull/1#r-A", "status": "already_fixed", "evidence": "commit 1"},
        {"id": "nope", "status": "false_positive", "evidence": "?"},
    ]), encoding="utf-8")
    res = CliRunner().invoke(_cli(), ["import", str(verdicts), "--repo", REPO, "--ledger", str(path), "--json"])
    assert res.exit_code == 1  # one unknown ref is a failure, not silently dropped
    out = json.loads(res.stdout)
    assert out["applied"] == 1 and out["unknown"] == ["nope"]


def test_cli_set_requires_evidence_to_close(tmp_path):
    path = tmp_path / "l.json"
    led = _seed(path)
    fid = next(iter(led.findings))
    res = CliRunner().invoke(_cli(), ["set", fid, "--status", "already_fixed", "--repo", REPO, "--ledger", str(path)])
    assert res.exit_code == 2
    assert Ledger(path, REPO).findings[fid]["status"] == "new"


def test_cli_report_markdown_lists_confirmed(tmp_path):
    path = tmp_path / "l.json"
    led = _seed(path)
    led.set_verdict(next(iter(led.findings)), "confirmed_open", evidence="x", current_location="src/app.py:12")
    led.save()
    out = tmp_path / "r.md"
    res = CliRunner().invoke(_cli(), ["report", "--repo", REPO, "--ledger", str(path), "--out", str(out)])
    assert res.exit_code == 0
    text = out.read_text(encoding="utf-8")
    assert "## Confirmed open" in text and "src/app.py:12" in text


def test_sync_rejects_bad_repo_name(tmp_path):
    with pytest.raises(SyncError):
        sync(Ledger(tmp_path / "l.json", "noslash"), FakeGitHub([[]]), sleep=no_sleep)


def test_graphql_error_is_not_retried_forever(ledger):
    calls = []

    def transport(q, v):
        calls.append(v)
        return {"errors": [{"message": "Field 'x' doesn't exist"}]}

    with pytest.raises(SyncError):
        sync(ledger, transport, sleep=no_sleep)
    assert len(calls) == 1
    assert sync_mod.MAX_ATTEMPTS > 1
