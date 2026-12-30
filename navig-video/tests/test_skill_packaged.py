"""The video skill lives inside ``navig_video`` — the only place package-data ships from
and the only root core's entry-point capability discovery scans after installation."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path


def test_the_video_skill_ships_inside_the_package():
    assert (files("navig_video") / "skills" / "video" / "SKILL.md").is_file()


def test_no_skill_sits_outside_the_package():
    plugin_root = Path(__file__).resolve().parent.parent
    assert not (plugin_root / "skills").exists(), "a root-level skills/ dir is dropped from the wheel"
