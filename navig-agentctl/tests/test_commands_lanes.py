"""CLI surface: the lane verbs are registered and the JSON envelope is stable."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from navig_agentctl.commands import agentctl_app

LANE_COMMANDS = {
    "lanes",
    "scan",
    "dispatch",
    "observe",
    "review",
    "conduct",
    "lane",
    "capabilities",
}


def test_lane_verbs_are_registered():
    names = {command.name for command in agentctl_app.registered_commands}
    assert LANE_COMMANDS <= names


def test_lanes_json_envelope_on_an_empty_board():
    result = CliRunner().invoke(agentctl_app, ["lanes", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    board = payload["board"]
    assert board["counts"] == {"building": 0, "in_process": 0, "review": 0, "later": 0}
    assert board["wip"]["limit"] == 5
    assert board["next_action"].startswith("nothing to do")


def test_capabilities_declares_unsupported_areas():
    result = CliRunner().invoke(agentctl_app, ["capabilities", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["transport"]["cdp_attach"] == "supported"
    assert payload["transport"]["relaunch_editor"] == "unsupported by design"
    assert payload["sessions"]["terminal_output_capture"] == "unsupported"
    assert payload["review"]["full_test_audit"].startswith("unsupported")
