"""Discovery: search order, contract parsing, and honest failure modes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig_glass import discover

VALID = {"protocol": 1, "name": "NAVIG Glass", "version": "0.2.0", "kinds": ["image", "document"]}


@pytest.fixture()
def fake_exe(tmp_path, monkeypatch):
    exe = tmp_path / "navig-glass.exe"
    exe.write_bytes(b"mz")
    return exe


def _fake_run(payload, monkeypatch, *, error: Exception | None = None):
    def run(args: list[str]) -> None:
        if error is not None:
            raise error
        Path(args[2]).write_text(json.dumps(payload), encoding="utf-8")

    monkeypatch.setattr(discover, "contract_run", run)


def test_env_override_is_first_and_honored(fake_exe, monkeypatch):
    monkeypatch.setenv("NAVIG_GLASS_EXE", str(fake_exe))
    _fake_run(VALID, monkeypatch)
    install = discover.find_install()
    assert install is not None
    assert install.exe == fake_exe
    assert install.contract is not None
    assert install.contract.version == "0.2.0"
    assert install.contract.kinds == ("image", "document")
    assert install.note is None
    assert discover.candidates()[0] == fake_exe


def test_known_dir_found_when_path_misses(tmp_path, monkeypatch):
    local = tmp_path / "local"
    exe = local / "Programs" / "NAVIG Glass" / "navig-glass.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"mz")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(discover.shutil, "which", lambda _name: None)
    _fake_run(VALID, monkeypatch)
    install = discover.find_install()
    assert install is not None and install.exe == exe


def test_garbage_contract_is_reported_not_guessed(fake_exe, monkeypatch):
    monkeypatch.setenv("NAVIG_GLASS_EXE", str(fake_exe))

    def run(args: list[str]) -> None:
        Path(args[2]).write_text("not json{", encoding="utf-8")

    monkeypatch.setattr(discover, "contract_run", run)
    install = discover.find_install()
    assert install is not None  # the executable exists — never hidden
    assert install.contract is None
    assert install.note and "unreadable" in install.note


def test_crashing_probe_is_no_contract_not_crash(fake_exe, monkeypatch):
    monkeypatch.setenv("NAVIG_GLASS_EXE", str(fake_exe))
    _fake_run(VALID, monkeypatch, error=RuntimeError("boom"))
    install = discover.find_install()
    assert install is not None and install.contract is None


def test_contract_requires_protocol_version_kinds(fake_exe, monkeypatch):
    monkeypatch.setenv("NAVIG_GLASS_EXE", str(fake_exe))
    for broken in (
        {**VALID, "protocol": 0},
        {**VALID, "version": ""},
        {**VALID, "version": 7},
        {**VALID, "kinds": "image"},
        {k: v for k, v in VALID.items() if k != "kinds"},
    ):
        _fake_run(broken, monkeypatch)
        install = discover.find_install()
        assert install is not None and install.contract is None, broken


def test_unknown_extra_keys_are_forward_compatible(fake_exe, monkeypatch):
    monkeypatch.setenv("NAVIG_GLASS_EXE", str(fake_exe))
    _fake_run({**VALID, "future_field": True}, monkeypatch)
    install = discover.find_install()
    assert install is not None and install.contract is not None


def test_probe_false_skips_spawn(fake_exe, monkeypatch):
    monkeypatch.setenv("NAVIG_GLASS_EXE", str(fake_exe))

    def run(_args: list[str]) -> None:
        raise AssertionError("probe=False must not spawn")

    monkeypatch.setattr(discover, "contract_run", run)
    install = discover.find_install(probe=False)
    assert install is not None and install.contract is None and install.note is None


def test_nothing_found_is_none(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "nope"))
    monkeypatch.delenv("NAVIG_GLASS_EXE", raising=False)
    monkeypatch.setattr(discover.shutil, "which", lambda _name: None)
    assert discover.find_install() is None


def test_macos_bundle_candidate_is_where_the_app_keeps_its_binary(monkeypatch):
    monkeypatch.setattr(discover.sys, "platform", "darwin")
    monkeypatch.setattr(discover.shutil, "which", lambda _name: None)
    names = [p.as_posix() for p in discover.candidates()]  # "/" on every OS, so this runs on Windows too
    assert any(p.endswith("/Applications/NAVIG Glass.app/Contents/MacOS/NAVIG Glass") for p in names)
    assert (Path("/usr/local/bin") / "navig-glass").as_posix() in names


def test_linux_install_dirs_are_searched(monkeypatch):
    monkeypatch.setattr(discover.sys, "platform", "linux")
    monkeypatch.setattr(discover.shutil, "which", lambda _name: None)
    names = [p.as_posix() for p in discover.candidates()]  # "/" on every OS, so this runs on Windows too
    assert "/opt/navig-glass/navig-glass" in names
    assert (Path.home() / ".local" / "bin" / "navig-glass").as_posix() in names


def test_the_bundle_executable_is_named_after_the_bundle(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    exe = discover._bundle_executable(str(tmp_path / "Applications" / "NAVIG Glass.app"))
    assert exe == tmp_path / "Applications" / "NAVIG Glass.app" / "Contents" / "MacOS" / "NAVIG Glass"


def test_the_viewer_is_detached_on_posix(tmp_path, monkeypatch):
    """Without a new session the viewer dies with the shell that started it — POSIX has
    no creation flags, so `start_new_session` is the only way to outlive the parent."""
    monkeypatch.setattr(discover.sys, "platform", "linux")
    captured: dict = {}

    def fake_popen(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs

    monkeypatch.setattr(discover.subprocess, "Popen", fake_popen)
    discover.spawn_viewer(tmp_path / "navig-glass", tmp_path / "x.png")
    assert captured["kwargs"] == {"start_new_session": True}
    assert "creationflags" not in captured["kwargs"]
