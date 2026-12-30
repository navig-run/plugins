"""Pinned-commit previews: real git, fake systemd and health check."""

import json
import os
import shutil
import subprocess
import sys

import pytest

from navig_devhost.engine import apps as apps_file
from navig_devhost.engine import paths, previews, units


def _symlinks(tmp_path) -> bool:
    try:
        os.symlink(tmp_path, tmp_path / "probe-link", target_is_directory=True)
    except OSError:
        return False
    return True


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


def _commit(repo, text):
    (repo / "app.txt").write_text(text, encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", text)


@pytest.fixture
def box(tmp_path, monkeypatch):
    if not _symlinks(tmp_path) or not shutil.which("git"):
        pytest.skip("needs git and symlinks")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _commit(repo, "one")
    (repo / ".env").write_text("A=1\n", encoding="utf-8")
    home = tmp_path / "cfg"
    home.mkdir()
    monkeypatch.setattr(paths, "devhost_dir", lambda: home)
    monkeypatch.setattr(previews, "_unit_dir", lambda: tmp_path / "units")
    monkeypatch.setattr(units, "systemctl", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(units, "journal", lambda unit, lines: "")
    health = {"ok": True}
    monkeypatch.setattr(previews, "healthy", lambda *a: health["ok"])
    # The "build" is a small script run by the real runner; npm itself is not needed.
    monkeypatch.setattr(previews, "_install", lambda *a: None)
    build = [sys.executable, "-c", "import pathlib,sys;'bad' in open('app.txt').read() and sys.exit(1);"
                                   "pathlib.Path('dist').mkdir()"]
    monkeypatch.setattr(previews, "_command", lambda argv, cwd: argv)
    (home / "apps.json").write_text(json.dumps({"apps": {"web": {"port": 3000, "preview": {
        "repo": str(repo), "port": 3001, "start": ["node", "s.js"], "build": build, "artifact": "dist",
        "env": {"URL": "https://web.test"}}}}}), encoding="utf-8")
    return repo, health


def _deploy():
    previews.deploy(apps_file.load(), "web", log=lambda m: None)
    return previews.current_build(apps_file.load(), "web")


def test_deploy_builds_the_commit_and_copies_env(box):
    build = _deploy()
    assert (build / "app.txt").read_text(encoding="utf-8") == "one"
    assert (build / ".env").exists() and (build / "dist").is_dir()
    assert previews.history("web")[-1]["ok"]


def test_failed_build_and_failed_health_change_nothing(box):
    repo, health = box
    first = _deploy()
    _commit(repo, "bad")
    with pytest.raises(previews.PreviewError, match="build failed"):
        _deploy()
    _commit(repo, "two")
    health["ok"] = False
    with pytest.raises(previews.PreviewError, match="switched back"):
        _deploy()
    assert previews.current_build(apps_file.load(), "web") == first
    assert [r["ok"] for r in previews.history("web")] == [True, False, False]
    assert not list(first.parent.glob(".*.tmp"))


def test_dirty_checkout_is_refused(box):
    repo, _ = box
    (repo / "app.txt").write_text("edited", encoding="utf-8")
    with pytest.raises(previews.PreviewError, match="uncommitted"):
        _deploy()


def test_two_rollbacks_go_two_versions_back(box):
    repo, health = box
    apps = apps_file.load()
    first = _deploy()
    _commit(repo, "two")
    second = _deploy()
    _commit(repo, "three")
    third = _deploy()
    previews.rollback(apps, "web", log=lambda m: None)
    assert previews.current_build(apps, "web") == second
    health["ok"] = False
    with pytest.raises(previews.PreviewError, match="kept the build"):
        previews.rollback(apps, "web", log=lambda m: None)
    assert previews.current_build(apps, "web") == second != third
    health["ok"] = True
    previews.rollback(apps, "web", log=lambda m: None)
    assert previews.current_build(apps, "web") == first
    with pytest.raises(previews.PreviewError, match="no earlier"):
        previews.rollback(apps, "web", log=lambda m: None)


def test_prune_keeps_live_and_newest(box):
    repo, _ = box
    builds = [_deploy()]
    for text in ("two", "three", "four", "five"):
        _commit(repo, text)
        builds.append(_deploy())
    assert [b.exists() for b in builds] == [False, True, True, True, True]


def test_unit_text_quotes_and_runs_through_current(box):
    text = previews.unit_text(apps_file.load(), apps_file.load().get("web"))
    assert "/web/current" in text and "Environment=URL=https://web.test" in text


def test_rollback_after_a_b_a_returns_to_b(box):
    repo, _ = box
    apps = apps_file.load()
    first = _deploy()
    rev = previews.history("web")[-1]["rev"]
    _commit(repo, "two")
    second = _deploy()
    previews.deploy(apps, "web", rev, log=lambda m: None)
    assert previews.current_build(apps, "web") == first
    previews.rollback(apps, "web", log=lambda m: None)
    assert previews.current_build(apps, "web") == second
    previews.rollback(apps, "web", log=lambda m: None)
    assert previews.current_build(apps, "web") == first


def test_a_build_that_was_rolled_back_is_not_a_rollback_target(box):
    repo, _ = box
    apps = apps_file.load()
    _deploy()
    _commit(repo, "two")
    second = _deploy()
    _commit(repo, "three")
    _deploy()
    previews.rollback(apps, "web", log=lambda m: None)
    _commit(repo, "four")
    _deploy()
    previews.rollback(apps, "web", log=lambda m: None)
    assert previews.current_build(apps, "web") == second


def test_a_unit_someone_else_wrote_is_not_replaced(tmp_path, monkeypatch):
    app = apps_file.App.__new__(apps_file.App)
    monkeypatch.setattr(previews, "_unit_dir", lambda: tmp_path)
    monkeypatch.setattr(previews, "_preview_of", lambda _app: type("P", (), {"unit": "web"}))
    monkeypatch.setattr(previews, "unit_text", lambda *_a: f"Description=web {previews._MANAGED}")
    monkeypatch.setattr(units, "systemctl", lambda *a, **k: None)
    unit = tmp_path / "web.service"
    unit.write_text("[Unit]\nDescription=mine\n", encoding="utf-8")
    with pytest.raises(previews.PreviewError):
        previews._write_unit(None, app)
    assert "mine" in unit.read_text(encoding="utf-8")
    unit.unlink()
    previews._write_unit(None, app)
    previews._write_unit(None, app)  # its own unit is updated freely
