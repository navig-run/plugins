"""git log subjects must decode correctly whatever the repo's i18n encoding says.

`i18n.logOutputEncoding` (falling back to `i18n.commitEncoding`) makes git re-encode
its log output; the engine decodes as UTF-8, so without `--encoding=UTF-8` a latin-1
repo's "café" came back as "caf\ufffd".
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from navig_github.engine.diff import BackupCompare

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _latin1_repo(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "i18n.commitEncoding", "ISO-8859-1")
    msg = tmp_path / "msg.txt"
    for subject in ("first", "café"):
        (repo / "f.txt").write_text(subject, encoding="utf-8")
        _git(repo, "add", "f.txt")
        msg.write_bytes(subject.encode("latin-1") + b"\n")
        _git(repo, "commit", "-q", "-F", str(msg))
    return repo


def test_repository_log_decodes_a_latin1_subject(tmp_path):
    repo = _latin1_repo(tmp_path)
    log = BackupCompare().get_repository_log(repo)
    assert [c["message"] for c in log] == ["café", "first"]


def test_commits_between_decode_a_latin1_subject(tmp_path):
    repo = _latin1_repo(tmp_path)
    out = subprocess.run(["git", "rev-list", "--reverse", "HEAD"], cwd=repo,
                         capture_output=True, text=True, check=True).stdout.split()
    commits = BackupCompare()._get_commits_between(repo, out[0], out[1])
    assert [c["message"] for c in commits] == ["café"]
