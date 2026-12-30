"""An explicit `-C` workspace is resolved where the operator typed it, not in the space.

``navig`` chdir's into the active space before a command runs and stashes the real
directory in ``NAVIG_INVOCATION_CWD``; a relative ``-C ./channel`` must follow that.
"""
from __future__ import annotations

from pathlib import Path

from navig_video.workspace import default_workspace


def test_relative_explicit_workspace_follows_the_invocation_cwd(tmp_path, monkeypatch):
    typed_in = tmp_path / "a"
    space = tmp_path / "b"
    typed_in.mkdir()
    space.mkdir()
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(typed_in))
    monkeypatch.chdir(space)

    assert default_workspace(Path("ch")) == (typed_in / "ch").resolve()


def test_absolute_explicit_workspace_is_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(tmp_path))
    target = tmp_path / "elsewhere"
    assert default_workspace(target) == target.resolve()
