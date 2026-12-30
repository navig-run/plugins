"""``navig distribution broadcast pin`` — the snapshot a workspace's jobs import.

Runs against a throwaway git repo shaped like navig (the three pinned package
folders). The swap must be all-or-nothing: a snapshot that does not import
from itself never replaces the working pin.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from navig_distribution.broadcast import pin as BP

_GIT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX")


def _git(repo: Path, *args: str) -> str:
    # identity via -c, never `git config`: nothing is written outside the tmp repo
    cmd = ["git", "-c", "user.name=pin-test", "-c", "user.email=pin@test.invalid",
           "-c", "commit.gpgsign=false", "-C", str(repo), *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for name in _GIT_ENV:  # a git hook's GIT_DIR would aim these commands at the outer repo
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("NAVIG_REPO", raising=False)
    root = tmp_path / "navig"
    for src, name in BP.PINNED_PACKAGES:
        pkg = root / src
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text(f"WHO = {name!r}\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _commit_broken_text(repo: Path) -> str:
    (repo / "plugins/navig-text/navig_text/__init__.py").write_text(
        "raise ImportError('broken on purpose')\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "break navig_text")
    return _git(repo, "rev-parse", "HEAD")


def test_pin_snapshots_every_package_and_records_itself(tmp_path, repo):
    ws = tmp_path / "ws"
    ws.mkdir()
    result = BP.pin(ws, repo, "HEAD", fetch=False)

    assert result.sha == _git(repo, "rev-parse", "HEAD")
    for _, name in BP.PINNED_PACKAGES:
        assert (ws / "_pin/site" / name / "__init__.py").is_file()
    record = BP.pin_record(ws)
    assert record == {"ref": "HEAD", "sha": result.sha, "repo": str(repo)}
    assert not (ws / "_pin/site.new").exists()
    assert not (ws / "_pin/stage").exists()


def test_a_snapshot_that_does_not_import_keeps_the_old_pin(tmp_path, repo):
    ws = tmp_path / "ws"
    ws.mkdir()
    good = BP.pin(ws, repo, "HEAD", fetch=False)
    _commit_broken_text(repo)

    with pytest.raises(BP.PinError):
        BP.pin(ws, repo, "HEAD", fetch=False)

    assert BP.pin_record(ws)["sha"] == good.sha
    assert "WHO" in (ws / "_pin/site/navig_text/__init__.py").read_text(encoding="utf-8")
    assert not (ws / "_pin/site.new").exists()


def test_repin_replaces_the_snapshot(tmp_path, repo):
    ws = tmp_path / "ws"
    ws.mkdir()
    BP.pin(ws, repo, "HEAD", fetch=False)
    (repo / "plugins/navig-social/navig_social/__init__.py").write_text(
        "WHO = 'navig_social v2'\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "v2")

    second = BP.pin(ws, repo, "HEAD", fetch=False)

    assert BP.pin_record(ws)["sha"] == second.sha
    assert "v2" in (ws / "_pin/site/navig_social/__init__.py").read_text(encoding="utf-8")
    assert not (ws / "_pin/site.old").exists()


def test_repo_resolution_order(tmp_path, repo, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(BP.PinError, match="no navig checkout"):
        BP.resolve_repo(ws)

    BP.pin(ws, repo, "HEAD", fetch=False)
    assert BP.resolve_repo(ws) == repo  # remembered by the pin itself

    monkeypatch.setenv("NAVIG_REPO", str(tmp_path / "not-a-repo"))
    with pytest.raises(BP.PinError, match="not a git checkout"):
        BP.resolve_repo(ws)
    assert BP.resolve_repo(ws, str(repo)) == repo  # --repo wins over the env


def test_an_unknown_ref_changes_nothing(tmp_path, repo):
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(BP.PinError):
        BP.pin(ws, repo, "no-such-ref", fetch=False)
    assert not (ws / "_pin/site").exists()


def test_the_import_probe_ignores_the_callers_folder(tmp_path, repo, monkeypatch):
    # `python -c` puts the cwd first on sys.path: run from a folder holding another copy
    # of a pinned package and a naive probe imports that copy (the gate runs from the
    # plugin folder, which holds the real navig_distribution)
    decoy = tmp_path / "decoy"
    (decoy / "navig_text").mkdir(parents=True)
    (decoy / "navig_text" / "__init__.py").write_text("WHO = 'decoy'\n", encoding="utf-8")
    monkeypatch.chdir(decoy)
    ws = tmp_path / "ws"
    ws.mkdir()

    result = BP.pin(ws, repo, "HEAD", fetch=False)

    assert BP.pin_record(ws)["sha"] == result.sha
