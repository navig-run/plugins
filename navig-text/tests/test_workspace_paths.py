"""A path the operator types resolves against where they typed it, not the active space.

The navig CLI chdir's into the active space before a command body runs and keeps the
launch directory in NAVIG_INVOCATION_CWD. ``navig text channel sync --workspace .``
used to resolve "." against the space: channel.json went unread and every gate
reported "master text not found: out/ALL-TEXTS.md" (2026-12-15).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig_text.workspace import default_workspace, resolve_master


@pytest.fixture
def launched_from(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    channel = tmp_path / "channel"
    (channel / "out").mkdir(parents=True)
    (channel / "out" / "ALL-TEXTS-rev8.md").write_text("# master\n", encoding="utf-8")
    (channel / "channel.json").write_text(json.dumps({"master": "out/ALL-TEXTS-rev8.md"}), encoding="utf-8")
    space = tmp_path / "space"
    space.mkdir()
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(channel))
    monkeypatch.delenv("NAVIG_WORKSPACE", raising=False)
    monkeypatch.delenv("NAVIG_VIDEO_WORKSPACE", raising=False)
    monkeypatch.chdir(space)  # what main.py does before the command runs
    return channel


def test_relative_workspace_flag_is_the_launch_directory(launched_from: Path):
    assert default_workspace(Path(".")) == launched_from.resolve()


def test_relative_workspace_reads_its_channel_json(launched_from: Path):
    ws = default_workspace(Path("."))
    assert resolve_master(ws) == launched_from.resolve() / "out" / "ALL-TEXTS-rev8.md"


def test_relative_env_workspace_is_the_launch_directory(launched_from: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NAVIG_WORKSPACE", ".")
    assert default_workspace() == launched_from.resolve()


def test_relative_master_flag_is_the_launch_directory(launched_from: Path):
    got = resolve_master(launched_from, Path("out/ALL-TEXTS-rev8.md"))
    assert got == launched_from.resolve() / "out" / "ALL-TEXTS-rev8.md"


def test_absolute_workspace_is_taken_as_given(launched_from: Path, tmp_path: Path):
    other = tmp_path / "elsewhere"
    assert default_workspace(other) == other
