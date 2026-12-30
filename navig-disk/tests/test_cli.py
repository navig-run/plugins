"""CLI contract tests (Windows, where the inventory lives)."""
from __future__ import annotations

import json
import os

import pytest
from typer.testing import CliRunner

from navig_disk.commands.disk import disk_app

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows inventory/SMART")

runner = CliRunner()


def test_overview_json() -> None:
    result = runner.invoke(disk_app, ["--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert "disks" in payload and "volumes" in payload


def test_list_json() -> None:
    result = runner.invoke(disk_app, ["list", "--json"])
    assert result.exit_code == 0, result.output
    assert isinstance(json.loads(result.stdout), list)


def test_volumes_json() -> None:
    result = runner.invoke(disk_app, ["volumes", "--json"])
    assert result.exit_code == 0, result.output
    assert isinstance(json.loads(result.stdout), list)


def test_health_json() -> None:
    result = runner.invoke(disk_app, ["health", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert "disks" in payload and "smartctl" in payload


def test_health_unknown_disk_exits_nonzero() -> None:
    result = runner.invoke(disk_app, ["health", "--disk", "9999"])
    assert result.exit_code != 0
