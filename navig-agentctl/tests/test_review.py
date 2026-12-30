"""The review engine: verdicts, blockers, attribution and the exact sentence."""

from __future__ import annotations

import subprocess
from pathlib import Path

from navig_agentctl import review

SID = "50192574-ed19-49db-b21e-d155480ffa7d"


def _git_ok(**overrides) -> dict:
    evidence = {
        "checked": True,
        "cwd": "E:/projects/apps/navig",
        "repo_root": "E:/projects/apps/navig",
        "worktree": "E:/projects/apps/navig",
        "branch": "main",
        "head": "a" * 40,
        "origin_main": "b" * 40,
        "head_on_origin_main": True,
        "branch_exists": True,
        "dirty_count": 0,
        "dirty_sample": [],
    }
    evidence.update(overrides)
    return evidence


def _safe_kwargs(**overrides):
    kwargs = {
        "session_id": SID,
        "title": "Navig Lens toolkits",
        "live": "idle",
        "state": "waiting",
        "closed": True,
        "last_text": (
            "Final answer: everything is landed and verified.\n"
            "### Close-out\n"
            "**Navig Lens toolkits** — small fixes across the lens toolkits\n"
            "Delivered:\n"
            "- Guarded the login button against double clicks\n"
            "- Added the session refresh on the login screen\n"
            "Verified: fast gate green\n"
            "Remaining: none\n"
            "SESSION CLOSED"
        ),
        "last_activity": "2026-10-20T21:10:00",
        "dispatched_at": "2026-10-20T21:00:00.000000Z",
        "cwd": "E:/projects/apps/navig",
        "branch": "main",
        "git": _git_ok(),
    }
    kwargs.update(overrides)
    return kwargs


def test_safe_verdict_says_the_exact_sentence():
    verdict = review.review_session(**_safe_kwargs())
    assert verdict["verdict"] == review.SAFE
    assert verdict["statement"].startswith("SESSION CAN BE CLOSED SAFELY")
    assert "SESSION CLOSED" in verdict["statement"]  # the session's own marker
    assert verdict["blocker_codes"] == []
    assert verdict["scope"]["quality_checked"] is False


def test_busy_session_cannot_close():
    verdict = review.review_session(**_safe_kwargs(live="busy"))
    assert verdict["verdict"] == review.BLOCKED
    assert "SESSION_BUSY" in verdict["blocker_codes"]
    assert verdict["statement"].startswith("SESSION CANNOT BE CLOSED SAFELY")


def test_open_turn_cannot_close():
    verdict = review.review_session(**_safe_kwargs(state="awaiting-tool-result"))
    assert "TURN_OPEN" in verdict["blocker_codes"]
    assert review.is_pending(verdict) is True


def test_missing_close_marker_cannot_close():
    verdict = review.review_session(**_safe_kwargs(closed=False, last_text="I think we should stop here."))
    assert "NO_CLOSE_MARKER" in verdict["blocker_codes"]


def test_no_new_turn_after_dispatch_cannot_close():
    verdict = review.review_session(**_safe_kwargs(last_activity="2026-10-20T20:59:00"))
    assert "NO_NEW_TURN" in verdict["blocker_codes"]


def test_unresolved_session_cannot_close():
    verdict = review.review_session(**_safe_kwargs(session_id="", live="", state="", closed=False))
    assert "SESSION_UNRESOLVED" in verdict["blocker_codes"]


def test_shared_checkout_dirt_is_not_attributed_to_the_session():
    evidence = _git_ok(dirty_count=973, dirty_sample=[" M foreign.py"])
    verdict = review.review_session(**_safe_kwargs(git=evidence))
    assert "UNCOMMITTED_WORK" not in verdict["blocker_codes"]
    assert verdict["evidence"]["attribution"] == "shared checkout (not attributable)"


def test_session_worktree_dirt_blocks():
    worktree = "E:/projects/apps/navig/.dev/worktrees/feature-x"
    evidence = _git_ok(
        worktree=worktree, branch="feat/feature-x", branch_exists=True, head_on_origin_main=False,
        dirty_count=3, dirty_sample=[" M a.py", "?? b.py", " M c.py"],
    )
    verdict = review.review_session(**_safe_kwargs(cwd=worktree, git=evidence))
    assert "UNCOMMITTED_WORK" in verdict["blocker_codes"]
    assert "BRANCH_NOT_MERGED" in verdict["blocker_codes"]


def test_unmerged_branch_blocks_even_when_clean():
    worktree = "E:/projects/apps/navig/.dev/worktrees/feature-y"
    evidence = _git_ok(
        worktree=worktree, branch="feat/feature-y", branch_exists=True, head_on_origin_main=False
    )
    verdict = review.review_session(**_safe_kwargs(cwd=worktree, git=evidence))
    assert "BRANCH_NOT_MERGED" in verdict["blocker_codes"]


def test_land_claim_without_ancestry_and_gone_branch_is_not_evidence():
    worktree = "E:/projects/apps/navig/.dev/worktrees/feature-z"
    evidence = _git_ok(
        worktree=worktree,
        branch="feat/feature-z",
        branch_exists=False,
        head_on_origin_main=False,
    )
    verdict = review.review_session(
        **_safe_kwargs(
            cwd=worktree,
            git=evidence,
            last_text="Final answer: landed as 1234abc on main and verified.",
        )
    )
    assert "LAND_NOT_VERIFIED" in verdict["blocker_codes"]


def test_pending_semantics_distinguish_keep_working_from_leftovers():
    pending = review.review_session(**_safe_kwargs(live="busy"))
    worktree = "E:/projects/apps/navig/.dev/worktrees/feature-q"
    leftover_git = _git_ok(
        worktree=worktree, branch="feat/feature-q", branch_exists=True,
        head_on_origin_main=False, dirty_count=2, dirty_sample=[" M a.py", "?? b.py"],
    )
    leftover = review.review_session(**_safe_kwargs(cwd=worktree, git=leftover_git))
    assert review.is_pending(pending) is True
    assert review.is_pending(leftover) is False
    assert "UNCOMMITTED_WORK" in leftover["blocker_codes"]


def test_git_evidence_reads_a_real_repository(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    git("add", "a.txt")
    git("commit", "-m", "one")
    (repo / "a.txt").write_text("two\n", encoding="utf-8")

    evidence = review.git_evidence(str(repo))
    assert evidence["checked"] is True
    assert evidence["branch"] == "main"
    assert evidence["dirty_count"] == 1
    assert evidence["head"] == evidence["head"].strip()


def test_summary_card_is_a_short_magazine_page():
    text = (
        "Final answer.\n"
        "- Built the login guard\n"
        "- Added the refresh on the login screen\n"
        "- Wired the regression tests\n"
        "Verified: fast gate green\n"
        "Remaining: none"
    )
    summary = review.summarize(
        title="Login button",
        about="Fix the login button",
        last_text=text,
        verdict=review.SAFE,
        blockers=[],
        closed=True,
    )
    assert summary["headline"] == "Login button"
    assert summary["about"].startswith("Fix the login button")
    assert summary["bullets"][:2] == ["Built the login guard", "Added the refresh on the login screen"]
    assert summary["verified"] == "fast gate green"
    assert len(summary["bullets"]) <= review.MAX_BULLETS
    card = review.card_markdown(summary, session_id=SID, reviewed_at="2026-10-21T00:00:00Z")
    assert card.startswith("# ✅ SESSION CAN BE CLOSED SAFELY")
    assert "## Login button" in card
    assert "### Delivered" in card
    assert "**Verified** · fast gate green" in card
    assert "**Close-out** · the session ended with" in card


def test_summary_falls_back_to_sentences_and_shows_blockers():
    summary = review.summarize(
        title="Unfinished",
        about="",
        last_text="The first guard was added. The second path still needs work.",
        verdict=review.BLOCKED,
        blockers=[{"code": "NO_CLOSE_MARKER", "message": "no close-out"}],
    )
    assert summary["bullets"]
    card = review.card_markdown(summary, session_id="")
    assert "# ⛔ SESSION CANNOT BE CLOSED SAFELY" in card
    assert "**Blockers** · NO_CLOSE_MARKER" in card


def test_summary_uses_the_session_written_close_out_card():
    text = (
        "Some narration first.\n"
        "### Close-out\n"
        "**Custom headline** — one line about the session\n"
        "Delivered:\n"
        "- Bullet A\n"
        "- Bullet B\n"
        "Verified: gate green\n"
        "Remaining: none\n"
        "SESSION CLOSED"
    )
    summary = review.summarize(
        title="Tab title",
        about="First prompt",
        last_text=text,
        verdict=review.SAFE,
        blockers=[],
        closed=True,
    )
    assert summary["headline"] == "Tab title"          # identity, not invented by the card
    assert summary["about"] == "First prompt"
    assert summary["bullets"] == ["Bullet A", "Bullet B"]
    assert summary["verified"] == "gate green"
    assert summary["remaining"] == "none"


def test_closed_without_the_close_out_card_is_blocked():
    verdict = review.review_session(**_safe_kwargs(last_text="Done, verified.\nSESSION CLOSED"))
    assert verdict["verdict"] == review.BLOCKED
    assert "NO_CLOSE_OUT_CARD" in verdict["blocker_codes"]
    assert review.is_pending(verdict) is True
