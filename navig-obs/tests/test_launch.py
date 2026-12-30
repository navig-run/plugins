"""`navig obs launch`: one start, verified, and no second OBS."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_obs import launch as launcher
from navig_obs.commands.obs import obs_app


def _run(*args: str):
    return CliRunner().invoke(obs_app, ["launch", *args, "--json"])


def test_a_running_obs_is_not_started_twice(monkeypatch):
    monkeypatch.setattr(launcher, "executable", lambda: Path("obs"))
    started = []
    assert launcher.launch(running=lambda: True, spawn=started.append) is True
    assert started == []


def test_success_is_claimed_only_after_the_process_is_seen(monkeypatch):
    monkeypatch.setattr(launcher, "executable", lambda: Path("obs"))
    seen = iter([False, False, True])
    assert launcher.launch(running=lambda: next(seen), spawn=lambda p: None, sleep=lambda s: None) is False
    with pytest.raises(launcher.LaunchError, match="not running after"):
        launcher.launch(wait=1, running=lambda: False, spawn=lambda p: None, sleep=lambda s: None)


def test_a_missing_obs_is_a_failure_with_a_reason(monkeypatch):
    monkeypatch.setattr(launcher, "is_running", lambda: False)
    monkeypatch.setattr(launcher, "obs_install_dir", lambda: None)
    monkeypatch.setattr(launcher.launch, "__kwdefaults__", {**launcher.launch.__kwdefaults__, "running": lambda: False})
    result = _run()
    assert result.exit_code == 1
    assert "not installed" in json.loads(result.output)["error"]


def test_check_starts_nothing(monkeypatch):
    monkeypatch.setattr(launcher, "is_running", lambda: False)
    monkeypatch.setattr(launcher, "launch", lambda: pytest.fail("--check must not start OBS"))
    result = _run("--check")
    assert result.exit_code == 0 and json.loads(result.output) == {"running": False}
