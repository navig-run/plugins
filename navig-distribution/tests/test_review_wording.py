"""Outreach cards lead with the state and name the irreversible step; the digest leads with work."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from navig.telegram import cards

from navig_distribution import telegram_cards, vacation
from navig_distribution import telegram_outreach as outreach
from navig_distribution.commands import distribution as _commands  # noqa: F401 — import order
from navig_distribution.store import get_store

# ruff: noqa: F811 — a test parameter named after an imported fixture is how pytest injects it
from .test_telegram_cards import _clean_cards, review, store_path  # noqa: F401 — fixtures


def _text(screen):
    return cards.render(screen, cards.Context("dist", "x"))


def test_status_comes_first_and_approve_names_the_irreversible_step(review):
    summary, _ = _text(telegram_cards.summary_screen(review["draft"], review["target"],
                                                     account="serial"))
    assert summary.split("\n\n", 1)[1].startswith("Awaiting approval — nothing is posted")
    detail, rows = _text(telegram_cards.detail_screen(review["draft"], review["target"],
                                                      account="serial"))
    assert "Approve and post sends these words to GAZE testers now" in detail
    assert "cannot be unsent" in detail
    assert rows[0][0]["text"] == "Approve and post"


@pytest.mark.parametrize("state", ["rejected", "failed", "posted"])
def test_an_old_approve_press_cannot_override_a_decision(review, monkeypatch, state):
    cfg = outreach.load_config(review["path"])
    cfg["drafts"][0]["state"] = state
    outreach._save(cfg, review["path"])
    monkeypatch.setattr(outreach, "post_approved", lambda *a, **k: pytest.fail("posted"))
    tag = telegram_cards.text_tag(outreach._rendered(review["draft"], review["target"]))
    screen = telegram_cards._approve(review["draft"]["id"], tag)
    assert "Nothing was posted" in screen.text() or "already posted" in screen.text().lower()
    assert outreach.load_config(review["path"])["drafts"][0]["state"] == state


@pytest.mark.parametrize("state", ["rejected", "failed", "posted"])
def test_a_decided_draft_offers_no_approve(review, state):
    draft = {**review["draft"], "state": state}
    _, rows = _text(telegram_cards.detail_screen(draft, review["target"], account="serial"))
    assert not any("Approve" in b["text"] for row in rows for b in row)


def test_a_transport_timeout_is_unknown_not_refused(review):
    screen = telegram_cards.result_after_post(
        {"ok": False, "error": "TimeoutError: timed out"}, "d1", review["target"])
    assert screen.title.startswith("Outcome unknown")
    assert "Check the chat" in screen.body


def test_the_digest_leads_with_approvals_and_backlog_and_separates_testers():
    from navig_distribution.commands.vacation import _digest_text

    store = get_store()
    old = (datetime.now(timezone.utc) - timedelta(days=4)).replace(microsecond=0).isoformat()
    vacation.intake("How do I install it?", chat_id="1", sender="A", received_at=old, store=store)
    vacation.intake("count me in", chat_id="2", sender="B", store=store)
    text = _digest_text(vacation.digest(store=store))
    lines = text.splitlines()
    today = datetime.now(timezone.utc)
    assert lines[0].startswith("Vacation digest · ") and str(today.year) not in lines[0]
    assert lines[1] == "1 new reply awaits your approval"
    assert lines[2].startswith("Waiting: 2 to approve · 1 older than 2 days (oldest since ")
    assert text.index("Vacation mail") < text.index("received 1") < text.index("App testers")
    assert text.index("App testers") < text.index("GAZE android")
    assert text.rstrip().endswith("without your press.")
