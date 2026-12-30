"""adb resolver tests — one binary for adbutils and every shell-out.

No adb, no emulator, no device: resolution order is exercised with tmp files and
monkeypatched probes, and the runner/wait helpers with a recording fake.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from navig_mobile.engine.base import DeviceError


@pytest.fixture
def adb_mod(monkeypatch):
    from navig_mobile.engine.android import adb

    # Neutralise the machine: no env var, no SDK, no emulator installs, no PATH.
    monkeypatch.delenv(adb.ENV_KEY, raising=False)
    monkeypatch.setattr(adb, "_configured", lambda: None)
    monkeypatch.setattr(adb, "_sdk_dirs", lambda: [])
    monkeypatch.setattr(adb, "_emulator_dirs", lambda: [])
    monkeypatch.setattr(adb, "_which_adb", lambda: None)
    return adb


def _fake_adb(directory: Path) -> Path:
    exe = directory / ("adb.exe" if __import__("sys").platform.startswith("win") else "adb")
    exe.write_bytes(b"MZ" if exe.suffix == ".exe" else b"#!/bin/sh\n")
    return exe


def test_configured_path_wins(adb_mod, monkeypatch, tmp_path):
    configured = _fake_adb(tmp_path)
    monkeypatch.setattr(adb_mod, "_configured", lambda: configured)
    assert adb_mod.find_adb() == configured


def test_env_beats_sdk(adb_mod, monkeypatch, tmp_path):
    env_dir = tmp_path / "env"
    env_dir.mkdir()
    sdk_dir = tmp_path / "sdk"
    sdk_dir.mkdir()
    from_env = _fake_adb(env_dir)
    _fake_adb(sdk_dir)
    monkeypatch.setenv(adb_mod.ENV_KEY, str(from_env))
    monkeypatch.setattr(adb_mod, "_sdk_dirs", lambda: [sdk_dir])
    assert adb_mod.find_adb() == from_env


def test_emulator_install_counts(adb_mod, monkeypatch, tmp_path):
    """A machine with only LDPlayer still has a usable adb — it isn't on PATH."""
    emu_adb = _fake_adb(tmp_path)
    monkeypatch.setattr(adb_mod, "_emulator_dirs", lambda: [tmp_path])
    assert adb_mod.find_adb() == emu_adb


def test_dir_candidate_resolves_to_exe(adb_mod, monkeypatch, tmp_path):
    exe = _fake_adb(tmp_path)
    monkeypatch.setattr(adb_mod, "_sdk_dirs", lambda: [tmp_path])
    assert adb_mod.find_adb() == exe


def test_require_adb_error_is_actionable(adb_mod):
    with pytest.raises(DeviceError) as exc:
        adb_mod.require_adb()
    assert "No `adb` binary found" in str(exc.value)
    assert "adb_path" in str(exc.value)


def test_wire_exports_env_for_adbutils(adb_mod, monkeypatch, tmp_path):
    exe = _fake_adb(tmp_path)
    monkeypatch.setattr(adb_mod, "_configured", lambda: exe)
    assert adb_mod.wire() == exe
    import os

    assert os.environ[adb_mod.ENV_KEY] == str(exe)


def test_devices_parsing(adb_mod, monkeypatch):
    monkeypatch.setattr(adb_mod, "run", lambda args, **kw: (
        0, "List of devices attached\nemulator-5554\tdevice\n127.0.0.1:5555\toffline\n\n"))
    assert adb_mod.devices() == [("emulator-5554", "device"), ("127.0.0.1:5555", "offline")]


def test_wait_for_device_nudges_offline_once(adb_mod, monkeypatch):
    states = iter(["offline", "offline", "device"])
    calls: list[list[str]] = []
    monkeypatch.setattr(adb_mod, "state", lambda serial: next(states, "device"))
    monkeypatch.setattr(adb_mod, "run", lambda args, **kw: (calls.append(args) or (0, "")))
    monkeypatch.setattr(adb_mod.time, "sleep", lambda s: None)
    assert adb_mod.wait_for_device("emulator-5554", timeout=5) is True
    assert ["reconnect", "offline"] in calls


def test_wait_for_device_times_out(adb_mod, monkeypatch):
    monkeypatch.setattr(adb_mod, "state", lambda serial: "offline")
    monkeypatch.setattr(adb_mod, "run", lambda args, **kw: (0, ""))
    monkeypatch.setattr(adb_mod.time, "sleep", lambda s: None)
    assert adb_mod.wait_for_device("x", timeout=0.01, poll=0) is False


def test_shell_quote():
    from navig_mobile.engine.android.adb import shell_quote

    assert shell_quote("com.foo/Bar") == "com.foo/Bar"
    assert shell_quote("hello world") == "'hello world'"
    assert shell_quote("it's") == "'it'\\''s'"
