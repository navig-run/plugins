"""CLI smoke tests via CliRunner — the surface an operator and cron actually call."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from navig_tasks.commands.tasks import tasks_app

runner = CliRunner()


def _json(result) -> object:
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_add_list_done_show_round_trip():
    added = _json(
        runner.invoke(
            tasks_app,
            ["add", "Reply to the supplier", "--project", "NAVIG", "--due", "tomorrow", "--json"],
        )
    )
    assert added["title"] == "Reply to the supplier"
    task_id = added["id"]

    rows = _json(runner.invoke(tasks_app, ["list", "--project", "NAVIG", "--json"]))
    assert [row["id"] for row in rows] == [task_id]

    done = _json(runner.invoke(tasks_app, ["done", task_id, "--json"]))
    assert done["status"] == "done"

    shown = _json(runner.invoke(tasks_app, ["show", task_id, "--json"]))
    assert shown["task"]["status"] == "done"
    assert any(event["kind"] == "task.done" for event in shown["events"])


def test_the_recurrence_long_option_is_accepted():
    added = _json(
        runner.invoke(
            tasks_app,
            [
                "add", "Every third day", "--project", "NAVIG",
                "--recurrence", "every-3-days", "--json",
            ],
        )
    )
    assert added["recurrence"] == "every-3-days"


def test_status_is_machine_readable():
    data = _json(runner.invoke(tasks_app, ["status", "--json"]))
    assert "tasks" in data
    assert "triggers" in data
    assert "approvals" in data


def test_a_trigger_and_its_action_can_be_created_from_the_cli():
    created = _json(
        runner.invoke(
            tasks_app,
            [
                "triggers", "add",
                "--project", "NAVIG",
                "--kind", "cron",
                "--schedule", "0 9 * * *",
                "--action", "notify_telegram",
                "--title", "Morning check",
                "--body", "Three people to write today.",
                "--json",
            ],
        )
    )
    assert created["kind"] == "cron"
    assert created["actions"][0]["kind"] == "notify_telegram"
    assert created["actions"][0]["config"]["title"] == "Morning check"

    rows = _json(runner.invoke(tasks_app, ["triggers", "list", "--json"]))
    assert rows[0]["id"] == created["id"]
    assert rows[0]["actions"][0]["kind"] == "notify_telegram"


def test_a_bad_schedule_is_a_clean_refusal():
    result = runner.invoke(
        tasks_app,
        [
            "triggers", "add", "--project", "NAVIG", "--kind", "cron",
            "--schedule", "whenever", "--json",
        ],
    )
    assert result.exit_code == 1
    assert "schedule" in result.output.lower()


def test_review_dry_run_prints_the_card():
    runner.invoke(
        tasks_app,
        ["add", "Overdue thing", "--project", "NAVIG", "--due", "2000-01-01 09:00"],
    )
    result = runner.invoke(tasks_app, ["review", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "Overdue thing" in result.output
    assert "Dry run" in result.output
