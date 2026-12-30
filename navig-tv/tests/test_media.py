"""navig-tv: installing adb on each system, the volume level, and what may reach the TV."""

from __future__ import annotations

import io
import os
import zipfile

import pytest

from navig_tv import adb


@pytest.fixture
def shell(monkeypatch):
    """Answers by the start of the shell command; records every command sent."""
    class Shell:
        answers: dict = {}
        sent: list = []

        @classmethod
        def run(cls, _adb, args, *, serial="", **_kwargs):
            cls.sent.append(args[1] if len(args) == 2 else " ".join(args[1:]))
            for start, answer in cls.answers.items():
                if cls.sent[-1].startswith(start):
                    return answer
            raise adb.TvError("not found")

    Shell.sent = []
    monkeypatch.setattr(adb, "_run", Shell.run)
    return Shell


def test_volume_is_read_as_a_part_of_the_range(shell):
    shell.answers = {"cmd media_session": "[V] volume is 5 in range [0..20]"}
    assert adb.volume("adb") == 0.25


def test_volume_is_set_inside_the_range(shell):
    shell.answers = {"cmd media_session": "volume is 5 in range [0..20]"}
    assert adb.volume("adb", 0.5) == 0.5
    assert shell.sent[-1].endswith("--set 10")
    adb.volume("adb", 7)
    assert shell.sent[-1].endswith("--set 20")


def test_an_older_tv_uses_the_older_tool(shell):
    shell.answers = {"media volume": "volume is 1 in range [0..10]"}
    assert adb.volume("adb") == 0.1


def test_a_tv_without_a_level_says_none(shell):
    shell.answers = {"cmd media_session": "volume is 1 in range [1..1]", "media volume": ""}
    assert adb.volume("adb", 0.5) is None
    assert not any("--set" in line for line in shell.sent)


def test_only_a_package_name_reaches_the_tv(shell):
    with pytest.raises(adb.TvError):
        adb.launch("adb", "netflix; rm -rf /sdcard")
    assert shell.sent == []


@pytest.mark.parametrize("platform, system, name", [
    ("win32", "windows", "adb.exe"), ("linux", "linux", "adb"), ("darwin", "darwin", "adb")])
def test_adb_is_installed_for_this_system(monkeypatch, tmp_path, platform, system, name):
    asked = []
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(f"platform-tools/{name}", "binary")

    def download(url, timeout):
        asked.append(url)
        return io.BytesIO(archive.getvalue())

    monkeypatch.setattr("urllib.request.urlopen", download)
    monkeypatch.setattr(adb.sys, "platform", platform)
    monkeypatch.setattr(adb, "tools_dir", lambda: tmp_path)
    installed = adb.install_adb()
    assert asked[0].endswith(f"-{system}.zip")
    assert installed == tmp_path / "platform-tools" / name
    assert os.access(installed, os.X_OK)


def test_a_failed_download_is_one_sentence(monkeypatch, tmp_path):
    def offline(url, timeout):
        raise OSError("no network")

    monkeypatch.setattr("urllib.request.urlopen", offline)
    monkeypatch.setattr(adb, "tools_dir", lambda: tmp_path)
    with pytest.raises(adb.TvError, match="no network"):
        adb.install_adb()
