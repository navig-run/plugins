"""The review and campaign cards carry a rich body as well as the plain one.

A rich message has block vocabulary — ordered lists, tables, folds, marks,
timestamps — that ``parse_mode=HTML`` rejects outright. So a card authors both
bodies from the same rows, and the transport picks. These tests pin the half a
unit test can see: the rich body is actually produced, it uses the blocks the
plain body cannot, and a title with an ``&`` in it is escaped rather than
splitting the tag it sits in.
"""

from __future__ import annotations

from navig_tasks import telegram_cards as TC


def _digest() -> dict:
    return {
        "total": 2,
        "projects": [
            {
                "id": "p1",
                "title": "dream-team",
                "tasks": [
                    {
                        "id": "t1",
                        "title": "State the weight cadence & cadence",
                        "bucket": "overdue",
                        "due_at": "2026-10-24T09:00:00Z",
                        "owner": "human",
                    },
                    {
                        "id": "t2",
                        "title": "Send the audit",
                        "bucket": "today",
                        "due_at": "2026-10-26T15:00:00Z",
                        "owner": "agent",
                    },
                ],
            }
        ],
    }


def test_the_review_screen_authors_a_rich_body():
    screen = TC.review_screen(_digest())
    assert screen.rich_body is not None
    # The plain body is still there, and is still what a classic send carries.
    assert "🗂 2 tasks need you" in screen.body


def test_the_rich_review_uses_lists_marks_and_local_times():
    digest = _digest()
    rich = TC._review_rich(digest, TC._flat_tasks(digest))
    assert "<ol>" in rich and rich.count("<li>") == 2
    assert "<mark>1 overdue</mark>" in rich
    assert "<tg-time unix=" in rich
    # The project becomes a heading between two lists, not a bare line.
    assert "<h3>📁 dream-team</h3>" in rich


def test_a_title_is_escaped_once_and_lands_inside_its_tag():
    digest = _digest()
    rich = TC._review_rich(digest, TC._flat_tasks(digest))
    assert "cadence &amp; cadence" in rich
    assert "cadence & cadence" not in rich


def test_the_campaign_rich_body_folds_its_tasks_below_a_table():
    campaign = {"id": "c1", "title": "Vacation", "goal": "Return to a clean state."}
    progress = {
        "phase": "prepare",
        "overall": {"done": 0, "total": 17, "cancelled": 4},
        "advance_blocker": "7 task(s) left in 'prepare'",
        "can_advance": False,
    }
    tasks = [{"title": "Lock dates", "status": "open"}]
    rich = TC._campaign_rich(
        campaign, progress, current={"done": 0, "total": 7, "percent": 0}, tasks=tasks
    )
    assert "<blockquote>Return to a clean state.</blockquote>" in rich
    assert "<table bordered striped>" in rich
    assert "<details><summary>Tasks in this phase · 1</summary>" in rich
    assert "<mark>Next:</mark>" in rich


def test_a_task_detail_reads_as_a_sheet_with_the_note_quoted():
    task = {
        "id": "t1",
        "title": "State the weight cadence",
        "status": "in_progress",
        "owner": "human",
        "priority": "high",
        "project_id": "dream-team",
        "recurrence": "weekly",
        "due_at": "2026-10-24T09:00:00Z",
        "notes": "One row is a day or a week — nobody knows.",
        "tags": ["metrics"],
        "links": ["https://example.test/metrics.csv"],
    }
    screen = TC.task_screen(task, project_title="dream-team")
    rich = screen.rich_body
    assert "<mark>in progress</mark>" in rich
    assert "<table bordered>" in rich and "<td>dream-team</td>" in rich
    assert "<blockquote>One row is a day or a week" in rich
    assert "<tg-time unix=" in rich and "overdue" in rich
    assert '<a href="https://example.test/metrics.csv">' in rich
    # A short note stays visible; only a long one is worth a fold.
    assert "<details>" not in rich


def test_a_long_task_note_folds_and_an_approval_folds_its_payload():
    task = {"id": "t2", "title": "Audit", "status": "open", "notes": "x" * 400}
    assert "<details><summary>Notes</summary>" in TC.task_screen(task).rich_body

    approval = {
        "id": "a1",
        "kind": "shell",
        "payload": {
            "action": {
                "kind": "shell",
                "config": {"command": "python post.py --approve", "token": "sk-live-123"},
            },
            "context": {"project_title": "SCHEMA", "message_subject": "Mondays."},
        },
    }
    rich = TC.approval_screen(approval).rich_body
    assert "<mark>shell</mark>" in rich
    assert "<blockquote>SCHEMA: run python post.py --approve</blockquote>" in rich
    assert "<details><summary>What will run</summary>" in rich
    # The secret never reaches the card, even behind a fold.
    assert "sk-live-123" not in rich
