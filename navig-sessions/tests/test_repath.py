"""History follows a moved project folder; temp home and app data only."""
from __future__ import annotations

import json

import pytest

from navig_sessions import repath


def _transcript(folder, cwd):
    folder.mkdir(parents=True)
    (folder / "s.jsonl").write_text(json.dumps({"cwd": cwd}) + "\n", encoding="utf-8")


@pytest.fixture
def world(tmp_path):
    home, app_data = tmp_path / "home", tmp_path / "appdata"
    new = tmp_path / "moved" / "proj"
    new.mkdir(parents=True)
    old = r"X:\work\proj"
    projects = home / ".claude" / "projects"
    _transcript(projects / repath.slug(old), old)
    _transcript(projects / repath.slug(old + r"\sub"), old + r"\sub")
    _transcript(projects / repath.slug(old + "-old"), old + "-old")  # a sibling, not a child
    (home / ".claude.json").write_text(
        json.dumps({"projects": {"X:/work/proj": {"history": [1]}}}), encoding="utf-8"
    )
    ws = app_data / "Code" / "User" / "workspaceStorage" / "abc"
    (ws / "chatSessions").mkdir(parents=True)
    (ws / "chatSessions" / "c.json").write_text("{}", encoding="utf-8")
    (ws / "workspace.json").write_text(json.dumps({"folder": repath.to_uri(old)}), encoding="utf-8")
    kwargs = {"home": home, "app_data": app_data, "backup_root": tmp_path / "backups"}
    return old, str(new), home, app_data, kwargs


def test_dry_run_changes_nothing(world):
    old, new, home, _app_data, kwargs = world
    before = sorted(str(p) for p in home.rglob("*"))
    result = repath.run([(old, new)], live_files=True, **kwargs)
    assert result["actions"] and result["backup"] is None
    assert sorted(str(p) for p in home.rglob("*")) == before


def test_apply_copies_backs_up_and_skips_siblings(world):
    old, new, home, app_data, kwargs = world
    result = repath.run([(old, new)], apply=True, live_files=True, **kwargs)
    projects = home / ".claude" / "projects"
    assert (projects / repath.slug(new) / "s.jsonl").is_file()
    assert (projects / repath.slug(new + r"\sub") / "s.jsonl").is_file()
    assert not (projects / repath.slug(new + "-old")).exists()
    assert (projects / repath.slug(old)).is_dir()  # the old history stays
    keys = list(json.loads((home / ".claude.json").read_text(encoding="utf-8"))["projects"])
    assert keys == [new.replace("\\", "/")]
    copied = app_data / "Code" / "User" / "workspaceStorage" / repath.workspace_id(new)
    assert (copied / "chatSessions" / "c.json").is_file()
    assert result["backup"]
    again = repath.run([(old, new)], apply=True, live_files=True, **kwargs)
    assert {a["action"] for a in again["actions"]} <= {"done"}


def test_duplicate_keys_are_never_rewritten(world):
    old, new, home, _app_data, kwargs = world
    raw = '{"projects": {"X:/work/proj": {"a": 1}, "X:/work/proj": {"b": 2}}}'
    (home / ".claude.json").write_text(raw, encoding="utf-8")
    result = repath.run([(old, new)], apply=True, live_files=True, **kwargs)
    assert any(a["action"] == "error" for a in result["actions"])
    assert (home / ".claude.json").read_text(encoding="utf-8") == raw


def test_bad_moves_are_refused():
    with pytest.raises(repath.RepathError):
        repath.load_moves([(r"X:\a", r"X:\a\b")])
    assert repath.rewrite_text(r"see X:\a\f and X:\a-old", [(r"X:\a", r"Y:\a")]) == (
        r"see Y:\a\f and X:\a-old"
    )


def test_a_cut_short_copy_is_finished_by_the_next_run(world, monkeypatch):
    old, new, home, _app_data, kwargs = world
    real = repath.shutil.copy2

    def cut(source, target, **kw):
        if str(source).endswith("s.jsonl"):
            open(target, "wb").close()
            raise OSError("disk full")
        return real(source, target, **kw)

    monkeypatch.setattr(repath.shutil, "copy2", cut)
    try:
        repath.run([(old, new)], apply=True, live_files=True, **kwargs)
    except OSError:
        pass
    copy = home / ".claude" / "projects" / repath.slug(new) / "s.jsonl"
    assert not copy.exists()
    monkeypatch.setattr(repath.shutil, "copy2", real)
    repath.run([(old, new)], apply=True, live_files=True, **kwargs)
    assert copy.stat().st_size > 0
