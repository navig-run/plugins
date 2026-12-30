"""App discovery: never kill the operator's window, and say why when it cannot attach.

Every test here fakes the outside world (ports, processes, paths) — nothing launches or
inspects a real app.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from navig_perplexity import app as appmod


@pytest.fixture(autouse=True)
def _isolated_data(monkeypatch, tmp_path):
    """The exe cache is per-install data: keep tests out of the operator's real one."""
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "navig-data"))
    monkeypatch.delenv("NAVIG_PERPLEXITY_LAUNCHER", raising=False)


def test_override_env_wins_over_every_install_path(monkeypatch, tmp_path):
    fake = tmp_path / "Perplexity.exe"
    fake.write_bytes(b"")
    monkeypatch.setenv("NAVIG_PERPLEXITY_EXE", str(fake))
    assert appmod.app_paths() == [fake]
    assert appmod.find_exe() == fake


def test_missing_override_is_reported_not_invented(monkeypatch, tmp_path):
    monkeypatch.setenv("NAVIG_PERPLEXITY_EXE", str(tmp_path / "nope.exe"))
    # No real app on this machine to fall back to (the process probe is faked out).
    monkeypatch.setattr(appmod, "_exe_from_process", lambda: None)
    assert appmod.app_paths() == []
    assert appmod.find_exe() is None


def test_a_missing_override_falls_back_to_the_running_app(monkeypatch, tmp_path):
    """A wrong override must not hide an app that IS running: the process knows its path."""
    monkeypatch.setenv("NAVIG_PERPLEXITY_EXE", str(tmp_path / "nope.exe"))
    real = tmp_path / "Perplexity.exe"
    real.write_bytes(b"")
    monkeypatch.setattr(appmod, "_exe_from_process", lambda: real)
    assert appmod.find_exe() == real


def test_port_free_is_false_once_something_listens():
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        assert appmod.port_free(port) is False


def test_port_is_app_requires_the_perplexity_user_agent(monkeypatch):
    calls = {}

    def fake_http(url, timeout):
        calls["url"] = url
        return {"User-Agent": "Mozilla/5.0 Chrome/155 Electron/44 Perplexity/26.10.2"}

    monkeypatch.setattr(appmod, "_http_json", fake_http)
    assert appmod.port_is_app(9224) is True
    assert calls["url"].endswith(":9224/json/version")


def test_plain_chrome_is_not_the_app(monkeypatch):
    monkeypatch.setattr(
        appmod, "_http_json", lambda url, timeout: {"User-Agent": "Chrome/155.0.8059.84"}
    )
    assert appmod.port_is_app(9222) is False


def test_a_dead_port_is_not_the_app(monkeypatch):
    monkeypatch.setattr(appmod, "_http_json", lambda url, timeout: None)
    assert appmod.port_is_app(9224) is False


def test_status_explains_a_running_app_without_a_port(monkeypatch):
    monkeypatch.setattr(appmod, "find_port", lambda ports=None: None)
    monkeypatch.setattr(appmod, "find_exe", lambda: Path("C:/Program Files/Perplexity/Perplexity.exe"))
    monkeypatch.setattr(appmod, "is_running", lambda: True)
    info = appmod.status()
    assert info["ok"] is False
    assert info["state"] == "running_no_port"
    assert "Quit Perplexity" in info["hint"]


def test_status_is_ok_when_a_port_answers(monkeypatch):
    monkeypatch.setattr(appmod, "find_port", lambda ports=None: 9224)
    monkeypatch.setattr(appmod, "find_exe", lambda: Path("C:/x/Perplexity.exe"))
    monkeypatch.setattr(appmod, "is_running", lambda: True)
    info = appmod.status()
    assert info["ok"] is True
    assert info["state"] == "attached"
    assert info["port"] == 9224
    assert info["hint"] == ""


def test_launch_refuses_to_start_a_second_instance(monkeypatch, tmp_path):
    """The app is single-instance: relaunching only focuses it, so say so instead."""
    monkeypatch.setattr(appmod, "find_port", lambda ports=None: None)
    exe = tmp_path / "Perplexity.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(appmod, "find_exe", lambda: exe)
    monkeypatch.setattr(appmod, "is_running", lambda: True)
    result = appmod.launch(port=9224)
    assert result["ok"] is False
    assert "already running" in result["error"]


def test_launch_refuses_a_port_someone_else_owns(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod, "find_port", lambda ports=None: None)
    exe = tmp_path / "Perplexity.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(appmod, "find_exe", lambda: exe)
    monkeypatch.setattr(appmod, "is_running", lambda: False)
    monkeypatch.setattr(appmod, "port_free", lambda port: False)
    result = appmod.launch(port=9224)
    assert result["ok"] is False
    assert "already in use" in result["error"]


def test_launch_reports_a_missing_install(monkeypatch):
    monkeypatch.setattr(appmod, "find_port", lambda ports=None: None)
    monkeypatch.setattr(appmod, "find_exe", lambda: None)
    monkeypatch.setattr(appmod, "is_running", lambda: False)
    result = appmod.launch(port=9224)
    assert result["ok"] is False
    assert "not found" in result["error"]
    assert "NAVIG_PERPLEXITY_EXE" in result["hint"]


def test_launch_returns_the_existing_port_instead_of_opening_a_window(monkeypatch):
    monkeypatch.setattr(appmod, "find_port", lambda ports=None: 9224)
    result = appmod.launch(port=9211)
    assert result == {
        "ok": True,
        "port": 9224,
        "launched": False,
        "note": "already attachable on port 9224",
    }


def test_launch_starts_the_app_and_waits_for_the_port(monkeypatch, tmp_path):
    exe = tmp_path / "Perplexity.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(appmod, "find_port", lambda ports=None: None)
    monkeypatch.setattr(appmod, "find_exe", lambda: exe)
    monkeypatch.setattr(appmod, "is_running", lambda: False)
    monkeypatch.setattr(appmod, "port_free", lambda port: True)
    started = {}

    class FakeProc:
        pid = 4242

    def fake_popen(args, **kwargs):
        started["args"] = args
        started["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(appmod, "port_is_app", lambda port, timeout=0.5: True)
    result = appmod.launch(port=9224, wait_s=1.0)
    assert result["ok"] is True
    assert result["launched"] is True
    assert started["args"] == [str(exe), "--remote-debugging-port=9224"]
    # Detached: closing the terminal must not take the app with it.
    assert started["kwargs"]["stdin"] is subprocess.DEVNULL
