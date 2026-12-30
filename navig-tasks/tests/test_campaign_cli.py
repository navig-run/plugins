"""Campaign CLI smoke: create → attach → advance → checkpoint → verify → done."""

from __future__ import annotations

import json
import sys

from typer.testing import CliRunner

from navig_tasks.commands.tasks import tasks_app

runner = CliRunner()


def _json(result) -> object:
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_campaign_lifecycle_from_the_cli():
    created = _json(
        runner.invoke(
            tasks_app,
            [
                "campaigns", "create", "Ship v1",
                "--project", "NAVIG",
                "--goal", "Ship the thing",
                "--phases", "build,ship",
                "--tokens", "1000",
                "--start",
                "--json",
            ],
        )
    )
    campaign_id = created["id"]
    assert created["state"] == "active"
    assert created["phases"] == ["build", "ship"]

    listed = _json(runner.invoke(tasks_app, ["campaigns", "list", "--json"]))
    assert [row["id"] for row in listed] == [campaign_id]

    task = _json(
        runner.invoke(
            tasks_app,
            [
                "add", "Build it",
                "--project", "NAVIG",
                "--campaign", campaign_id,
                "--phase", "build",
                "--json",
            ],
        )
    )
    assert task["campaign_id"] == campaign_id
    assert task["phase"] == "build"

    filtered = _json(
        runner.invoke(
            tasks_app,
            ["list", "--campaign", campaign_id, "--phase", "build", "--json"],
        )
    )
    assert [row["id"] for row in filtered] == [task["id"]]

    _json(runner.invoke(tasks_app, ["done", task["id"], "--json"]))
    advanced = _json(
        runner.invoke(tasks_app, ["campaigns", "advance", campaign_id, "--json"])
    )
    assert advanced["from"] == "build" and advanced["to"] == "ship"

    checkpoint = _json(
        runner.invoke(
            tasks_app,
            [
                "campaigns", "checkpoint", campaign_id,
                "--status", "in_progress",
                "--done", "build complete",
                "--next", "ship it",
                "--json",
            ],
        )
    )
    assert checkpoint["checkpoint"]["round"] >= 1

    verified = _json(
        runner.invoke(
            tasks_app,
            [
                "campaigns", "verify", campaign_id,
                "--command", f'"{sys.executable}" -c "import sys; sys.exit(0)"',
                "--json",
            ],
        )
    )
    assert verified["verify"]["ok"] is True

    shown = _json(runner.invoke(tasks_app, ["campaigns", "show", campaign_id, "--json"]))
    assert shown["campaign"]["id"] == campaign_id
    assert shown["progress"]["phase"] == "ship"
    assert shown["receipts"]


def test_campaign_pause_resume_and_done_from_the_cli():
    created = _json(
        runner.invoke(
            tasks_app,
            [
                "campaigns", "create", "Only phase",
                "--project", "NAVIG",
                "--phases", "only",
                "--start",
                "--json",
            ],
        )
    )
    campaign_id = created["id"]
    task = _json(
        runner.invoke(
            tasks_app,
            ["add", "One", "--project", "NAVIG", "--campaign", campaign_id, "--json"],
        )
    )
    _json(runner.invoke(tasks_app, ["done", task["id"], "--json"]))
    _json(
        runner.invoke(
            tasks_app,
            ["campaigns", "checkpoint", campaign_id, "--status", "done", "--json"],
        )
    )

    paused = _json(runner.invoke(tasks_app, ["campaigns", "pause", campaign_id, "--json"]))
    assert paused["state"] == "paused"
    resumed = _json(
        runner.invoke(tasks_app, ["campaigns", "resume", campaign_id, "--json"])
    )
    assert resumed["campaign"]["state"] == "active"

    done = _json(runner.invoke(tasks_app, ["campaigns", "done", campaign_id, "--json"]))
    assert done["campaign"]["state"] == "done"
    assert done["campaign"]["terminal"] == "done"
    assert done["receipt"]["kind"] == "done"


def test_the_cli_refuses_a_checkpoint_without_evidence():
    _json(
        runner.invoke(
            tasks_app,
            [
                "campaigns", "create", "Evidence needed",
                "--project", "NAVIG",
                "--start",
                "--json",
            ],
        )
    )
    result = runner.invoke(
        tasks_app,
        [
            "campaigns", "checkpoint", "evidence-needed",
            "--evidence", "definitely-not-here.txt",
            "--json",
        ],
    )
    assert result.exit_code == 1
    assert "evidence" in result.output.lower()


def test_the_cli_starts_a_planned_campaign_by_resuming_it():
    created = _json(
        runner.invoke(
            tasks_app,
            ["campaigns", "create", "Planned", "--project", "NAVIG", "--json"],
        )
    )
    assert created["state"] == "planned"
    resumed = _json(
        runner.invoke(tasks_app, ["campaigns", "resume", "planned", "--json"])
    )
    assert resumed["campaign"]["state"] == "active"
