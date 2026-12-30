"""The CLI surface stays scriptable: registered verbs and parseable ``--json``."""

from __future__ import annotations

import json

from navig_router.commands.router import keys_app, router_app
from typer.testing import CliRunner


def test_the_documented_verbs_are_registered():
    names = {command.name for command in router_app.registered_commands}
    assert {
        "status", "providers", "aliases", "models", "test", "log", "stats",
    } <= names
    keys = {command.name for command in keys_app.registered_commands}
    assert {"status", "init", "revoke"} <= keys


def test_models_json_lists_the_alias_registry():
    result = CliRunner().invoke(router_app, ["models", "--json"])
    assert result.exit_code == 0, result.output
    entries = json.loads(result.output)
    assert any(entry["id"] == "navig/fast" for entry in entries)
    assert all(entry["object"] == "model" for entry in entries)


def test_test_dry_run_json_needs_no_provider():
    result = CliRunner().invoke(router_app, ["test", "navig/fast", "--dry-run", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["dry_run"] is True
    assert payload["targets"][0] == "deepseek/deepseek-chat"
    assert payload["strategy"] == "priority"
