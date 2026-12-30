"""Paths and JSON state: NAVIG_CONFIG_DIR is respected and a bad read is an error."""

from __future__ import annotations

import json

import pytest

from navig_voice import paths
from navig_voice.store import StateError, read_json, write_json


def test_config_root_follows_navig_config_dir(state_dir):
    assert paths.config_root() == state_dir
    assert paths.voice_dir() == state_dir / "voice"


def test_state_files_live_under_the_voice_dir(state_dir):
    assert paths.timers_path() == state_dir / "voice" / "timers.json"
    assert paths.alarms_path() == state_dir / "voice" / "alarms.json"
    assert paths.profile_path() == state_dir / "voice" / "profile.json"
    assert paths.plans_path() == state_dir / "voice" / "plans.json"


def test_describe_reports_every_path(state_dir):
    described = paths.describe()
    assert described["config_root"] == str(state_dir)
    assert described["timers"].endswith("timers.json")
    assert described["alarms"].endswith("alarms.json")
    assert described["profile"].endswith("profile.json")


def test_ensure_dir_creates_only_on_write(state_dir):
    assert not paths.voice_dir().exists()
    created = paths.ensure_dir()
    assert created.is_dir()


def test_read_json_missing_file_is_empty(tmp_path):
    assert read_json(tmp_path / "nope.json") == {}


def test_read_json_empty_file_is_empty(tmp_path):
    target = tmp_path / "empty.json"
    target.write_text("   \n", encoding="utf-8")
    assert read_json(target) == {}


def test_read_json_corrupt_file_raises_and_is_not_ignored(tmp_path):
    target = tmp_path / "broken.json"
    target.write_text("{not json", encoding="utf-8")
    with pytest.raises(StateError) as excinfo:
        read_json(target)
    assert "not valid JSON" in str(excinfo.value)
    assert target.read_text(encoding="utf-8") == "{not json"


def test_read_json_rejects_a_non_object(tmp_path):
    target = tmp_path / "list.json"
    target.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(StateError):
        read_json(target)


def test_write_json_roundtrip_and_creates_parents(tmp_path):
    target = tmp_path / "deep" / "nested" / "state.json"
    write_json(target, {"version": 1, "hello": "world"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 1, "hello": "world"}


def test_write_json_replaces_atomically(tmp_path):
    target = tmp_path / "state.json"
    write_json(target, {"value": 1})
    write_json(target, {"value": 2})
    assert json.loads(target.read_text(encoding="utf-8")) == {"value": 2}
    assert not [path for path in tmp_path.iterdir() if path.name.startswith(".state.json")]


def test_a_file_being_replaced_is_read_a_moment_later(tmp_path, monkeypatch):
    """Windows refuses the open while another process swaps the file in; that is not damage."""
    from navig_voice.store import read_json

    path = tmp_path / "state.json"
    path.write_text('{"a": 1}', encoding="utf-8")
    real, refusals = type(path).read_text, [PermissionError(13, "Permission denied") for _ in range(3)]

    def read_text(self, *args, **kwargs):
        if self == path and refusals:
            raise refusals.pop()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", read_text)
    assert read_json(path) == {"a": 1}
