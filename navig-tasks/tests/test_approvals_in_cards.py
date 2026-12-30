"""The approvals waiting for a human yes are visible from the cards, not just the app.

The real approval system is the Tasks app's inbox (``/approvals``); the Telegram
cards only ever showed tasks and campaigns, so an action blocked on a yes could sit
there unseen while the card reported "nothing due". Both cards now lead with it.
"""

from __future__ import annotations

from navig_tasks import telegram_cards as TC


def _digest() -> dict:
    return {
        "total": 1,
        "projects": [
            {
                "id": "p1",
                "title": "dream-team",
                "tasks": [{"id": "t1", "title": "Send the audit", "bucket": "today"}],
            }
        ],
    }


def _approval(approval_id: str = "ap-1", kind: str = "shell") -> dict:
    return {
        "id": approval_id,
        "kind": kind,
        "status": "pending",
        "payload": {"context": {"project_title": "SCHEMA"}},
    }


def test_the_review_card_leads_with_a_waiting_approval():
    screen = TC.review_screen(_digest(), approvals=[_approval()])
    assert "🔐" in screen.title
    # The first button row is the approval, before any task row.
    first = screen.rows[0][0]
    assert first.text.startswith("🔐 Approve")
    assert first.callback_data == "cd:tsk:open:ap-1"
    assert "1 approval waiting" in screen.body


def test_the_review_card_counts_the_approvals_and_says_what_is_waiting():
    screen = TC.review_screen(
        _digest(), approvals=[_approval("ap-1"), _approval("ap-2", "message")]
    )
    assert screen.rows[0][0].text == "🔐 Approve 2"
    assert "2 approvals waiting" in screen.rich_body
    assert "shell" in screen.rich_body


def test_a_card_without_approvals_has_no_approval_row():
    screen = TC.review_screen(_digest())
    assert all("🔐" not in button.text for row in screen.rows for button in row)
    assert "🔐" not in screen.title


def test_the_campaign_card_shows_only_its_own_approvals():
    campaign = {"id": "c1", "title": "Vacation", "goal": "Return to a clean state."}
    progress = {
        "phase": "prepare",
        "overall": {"done": 0, "total": 2},
        "phases": [{"phase": "prepare", "done": 0, "total": 2, "percent": 0}],
    }
    mine = _approval("ap-1")
    mine["payload"]["context"]["campaign_id"] = "c1"
    other = _approval("ap-2")
    other["payload"]["context"]["campaign_id"] = "c2"

    screen = TC.campaign_screen(campaign, progress, approvals=[mine])
    assert screen.rows[0][0].callback_data == "cd:tsk:open:ap-1"
    assert "🔐 Approvals waiting: 1" in screen.body
    assert "1 approval waiting" in screen.rich_body


class _Store:
    def __init__(self, rows):
        self.rows = rows

    def list_approvals(self, *, status="pending", limit=50):
        return self.rows[:limit]


def test_the_store_query_filters_to_one_campaign():
    mine = _approval("ap-1")
    mine["payload"]["context"]["campaign_id"] = "vacation-2026"
    other = _approval("ap-2")
    store = _Store([mine, other])
    assert [row["id"] for row in TC._pending_approvals(store, "vacation-2026")] == ["ap-1"]
    assert len(TC._pending_approvals(store)) == 2


def test_an_unreadable_inbox_does_not_break_the_card():
    class Broken:
        def list_approvals(self, **_kw):
            raise RuntimeError("disk gone")

    assert TC._pending_approvals(Broken()) == []
