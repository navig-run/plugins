"""The standalone space walk (navig absent) stops at navig's GLOBAL layer.

A global config dir nested inside a project must end the walk at the cwd — skipping it and
walking on filed generated variants under the OUTER project's ``.navig/refs``.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from navig_media_core import _compat


@pytest.fixture
def standalone(monkeypatch: pytest.MonkeyPatch) -> None:
    # ``None`` in sys.modules makes the guarded imports raise ImportError: the no-navig branch.
    monkeypatch.setitem(sys.modules, "navig.spaces.active", None)
    monkeypatch.setitem(sys.modules, "navig.platform.paths", None)


def test_global_dir_nested_in_a_project_stops_the_walk(
    standalone: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer = tmp_path / "outer"
    (outer / ".navig").mkdir(parents=True)
    (outer / "sandbox" / ".navig").mkdir(parents=True)
    work = outer / "sandbox" / "work"
    work.mkdir()
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(outer / "sandbox" / ".navig"))
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(work))

    assert _compat.active_working_dir() == work


def test_nearest_project_is_still_found(
    standalone: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    (project / ".navig").mkdir(parents=True)
    work = project / "a" / "b"
    work.mkdir(parents=True)
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "cfg" / ".navig"))
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(work))

    assert _compat.active_working_dir() == project
