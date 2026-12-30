"""Safe moves, trash/restore and hard-link-aware sizes, on temp folders only."""
from __future__ import annotations

import json
import os

import pytest
from typer.testing import CliRunner

from navig_disk import fsops, tree
from navig_disk.commands.disk import disk_app

runner = CliRunner()


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_TRASH_DIR", str(tmp_path / "trashroot"))
    # tmp_path sits below the user's AppData, which is allowed: only the folder itself is not.
    src = tmp_path / "src"
    (src / "sub" / "empty").mkdir(parents=True)
    (src / "a.txt").write_text("alpha", encoding="utf-8")
    (src / "sub" / "b.bin").write_bytes(b"\x00\x01" * 5000)
    return tmp_path


def _cross_volume(monkeypatch):
    monkeypatch.setattr(fsops, "same_volume", lambda *_: False)


def test_preview_changes_nothing(work):
    result = runner.invoke(disk_app, ["move", str(work / "src"), str(work / "dst"), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["applied"] is False
    assert (work / "src" / "a.txt").exists() and not (work / "dst").exists()


@pytest.mark.parametrize("cross", [False, True])
def test_move_and_restore(work, monkeypatch, cross):
    if cross:
        _cross_volume(monkeypatch)
    moved = fsops.move(work / "src", work / "dst")
    assert not (work / "src").exists()
    assert (work / "dst" / "sub" / "empty").is_dir()
    assert (work / "dst" / "a.txt").read_text(encoding="utf-8") == "alpha"
    fsops.restore(moved["id"], apply=True)
    assert (work / "src" / "a.txt").exists() and not (work / "dst").exists()
    with pytest.raises(fsops.MoveError):
        fsops.restore(moved["id"], apply=True)


@pytest.mark.parametrize("failure", ["copy_raises", "corrupt_copy"])
def test_failed_copy_keeps_the_original(work, monkeypatch, failure):
    _cross_volume(monkeypatch)
    if failure == "copy_raises":
        def boom(*_args):
            raise OSError("disk full")

        monkeypatch.setattr(fsops, "_copy_file", boom)
    else:
        real = fsops.shutil.copystat

        def corrupt(src, dst):
            with open(dst, "r+b") as handle:
                handle.write(b"X")  # same size, different content
            real(src, dst)

        monkeypatch.setattr(fsops.shutil, "copystat", corrupt)
    with pytest.raises(fsops.MoveError, match="original is untouched"):
        fsops.move(work / "src", work / "dst")
    assert (work / "src" / "sub" / "b.bin").stat().st_size == 10000
    assert not (work / "dst").exists()
    assert not list(work.glob(".dst.partial-*"))
    assert not [r for r in fsops.read_log() if not r["restored"]]


def test_refusals(work):
    (work / "full").mkdir()
    (work / "full" / "x").write_text("x", encoding="utf-8")
    with pytest.raises(fsops.MoveError, match="not empty"):
        fsops.plan_move(work / "src", work / "full")
    with pytest.raises(fsops.MoveError, match="inside the source"):
        fsops.plan_move(work / "src", work / "src" / "sub" / "x")
    root = os.path.splitdrive(str(work))[0] + os.sep
    for bad in (root, os.path.expanduser("~"), os.environ.get("SystemRoot", "/etc")):
        with pytest.raises(fsops.MoveError, match="refusing"):
            fsops.plan_trash(bad)
    result = runner.invoke(disk_app, ["trash", root, "--apply"])
    assert result.exit_code == 1


def test_trash_then_restore_by_original_path(work):
    result = runner.invoke(disk_app, ["trash", str(work / "src" / "a.txt"), "--apply", "--json"])
    assert result.exit_code == 0, result.output
    assert not (work / "src" / "a.txt").exists()
    result = runner.invoke(disk_app, ["restore", str(work / "src" / "a.txt"), "--apply"])
    assert result.exit_code == 0, result.output
    assert (work / "src" / "a.txt").read_text(encoding="utf-8") == "alpha"


def test_exact_counts_a_hard_link_once(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "_views").mkdir()
    (tmp_path / "real" / "f").write_bytes(b"z" * 1000)
    os.link(tmp_path / "real" / "f", tmp_path / "_views" / "f")
    data = tree.measure(tmp_path, exact=True)
    assert data["total"] == {"files": 2, "bytes": 2000, "unique_bytes": 1000, "linked_files": 1}
    view = next(r for r in data["rows"] if r["folder"] == "_views")
    assert view["unique_bytes"] == 0 and view["link_view"]
