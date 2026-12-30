"""CLI verbs: honest status/where/open, JSON shapes, and typed-path handling."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_glass import discover
from navig_glass.commands import glass_app

runner = CliRunner()
VALID = {"protocol": 1, "name": "NAVIG Glass", "version": "0.2.0", "kinds": ["image", "document"]}


@pytest.fixture()
def glass_env(tmp_path, monkeypatch):
    exe = tmp_path / "navig-glass.exe"
    exe.write_bytes(b"mz")

    def run(args: list[str]) -> None:
        Path(args[2]).write_text(json.dumps(VALID), encoding="utf-8")

    monkeypatch.setenv("NAVIG_GLASS_EXE", str(exe))
    monkeypatch.setattr(discover, "contract_run", run)
    opened: list[list[str]] = []
    monkeypatch.setattr(discover, "spawn_viewer", lambda e, t: opened.append([str(e), str(t)]))
    return exe, opened


def test_status_json_reports_verified_contract(glass_env):
    exe, _ = glass_env
    result = runner.invoke(glass_app, ["status", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["installed"] is True
    assert data["exe"] == str(exe)
    assert data["contract_read"] is True
    assert data["version"] == "0.2.0"
    assert data["kinds"] == ["image", "document"]


def test_status_exit_1_and_search_list_when_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "nope"))
    monkeypatch.delenv("NAVIG_GLASS_EXE", raising=False)
    monkeypatch.setattr(discover.shutil, "which", lambda _n: None)
    result = runner.invoke(glass_app, ["status", "--json"])
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["installed"] is False
    assert data["searched"], "an honest miss lists where it looked"


def test_where_prints_the_resolved_exe(glass_env):
    exe, _ = glass_env
    result = runner.invoke(glass_app, ["where"])
    assert result.exit_code == 0
    assert result.stdout.strip() == str(exe)


def test_open_spawns_the_same_binary_with_resolved_path(glass_env, tmp_path):
    exe, opened = glass_env
    target = tmp_path / "shot.png"
    target.write_bytes(b"\x89PNG")
    result = runner.invoke(glass_app, ["open", str(target), "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["ok"] is True
    assert opened == [[str(exe), str(target)]]


def test_open_missing_file_is_a_user_error_not_a_launch(glass_env, tmp_path):
    _, opened = glass_env
    result = runner.invoke(glass_app, ["open", str(tmp_path / "ghost.png")])
    assert result.exit_code == 1
    assert opened == []


def test_open_without_glass_fails_honestly(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "nope"))
    monkeypatch.delenv("NAVIG_GLASS_EXE", raising=False)
    monkeypatch.setattr(discover.shutil, "which", lambda _n: None)
    target = tmp_path / "a.png"
    target.write_bytes(b"\x89PNG")
    result = runner.invoke(glass_app, ["open", str(target), "--json"])
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data == {"ok": False, "error": "glass_not_installed", "path": str(target)}
