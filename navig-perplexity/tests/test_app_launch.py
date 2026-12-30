"""Restarting the app: the remembered exe, launcher discovery, and the Store-build refusal."""

from __future__ import annotations

import pytest

from navig_perplexity import app, app_launch

# Captured at import, before the conftest stub replaces it for each test.
_REAL_STORE_EXE = app_launch.store_exe


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("NAVIG_PERPLEXITY_EXE", raising=False)
    monkeypatch.delenv("NAVIG_PERPLEXITY_LAUNCHER", raising=False)
    monkeypatch.delenv("NAVIG_PERPLEXITY_LAUNCHER_DIRS", raising=False)
    monkeypatch.setattr(app, "_running_pids", lambda: [])
    return tmp_path


# ── the remembered executable ────────────────────────────────────────────


def test_a_store_path_is_recognised():
    assert app_launch.is_store_build(
        r"C:\Program Files\WindowsApps\PerplexityAI.PerplexityApp_1\app\Perplexity.exe"
    )
    assert app_launch.is_store_build("/Applications/Perplexity.app/Contents/MacOS/Perplexity") is False


def test_the_exe_is_remembered_and_reused_after_a_quit(tmp_path):
    exe = tmp_path / "Perplexity.exe"
    exe.write_bytes(b"MZ")
    app_launch.remember_exe(exe)
    assert app_launch.cached_exe() == exe
    assert app.find_exe() == exe


def test_a_remembered_path_that_vanished_is_ignored(tmp_path):
    exe = tmp_path / "Perplexity.exe"
    exe.write_bytes(b"MZ")
    app_launch.remember_exe(exe)
    exe.unlink()
    assert app_launch.cached_exe() is None


def test_a_running_process_teaches_the_cache(monkeypatch, tmp_path):
    exe = tmp_path / "Perplexity.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(app, "_exe_from_process", lambda: exe)
    assert app.find_exe() == exe
    assert app_launch.cached_exe() == exe


# ── launchers ────────────────────────────────────────────────────────────


def test_an_explicit_launcher_wins(monkeypatch, tmp_path):
    launcher = tmp_path / "start-perplexity.ps1"
    launcher.write_text("param($port)", encoding="utf-8")
    monkeypatch.setenv("NAVIG_PERPLEXITY_LAUNCHER", str(launcher))
    assert app_launch.launcher_candidates() == [launcher]


def test_a_missing_explicit_launcher_is_not_offered(monkeypatch, tmp_path):
    monkeypatch.setenv("NAVIG_PERPLEXITY_LAUNCHER", str(tmp_path / "nope.ps1"))
    assert app_launch.launcher_candidates() == []


def test_launcher_directories_are_scanned_for_perplexity_entries(monkeypatch, tmp_path):
    folder = tmp_path / "programs"
    folder.mkdir()
    (folder / "Perplexity.lnk").write_bytes(b"lnk")
    (folder / "Perplexity start.ps1").write_text("param($port)", encoding="utf-8")
    (folder / "Unrelated.lnk").write_bytes(b"lnk")
    monkeypatch.setenv("NAVIG_PERPLEXITY_LAUNCHER_DIRS", str(folder))
    names = sorted(path.name for path in app_launch.launcher_candidates())
    assert "Perplexity.lnk" in names
    assert "Perplexity start.ps1" in names
    assert "Unrelated.lnk" not in names


def test_the_store_refusal_names_the_port_and_the_way_out():
    refusal = app_launch.store_launch_error(9224)
    assert refusal["ok"] is False
    assert refusal["store_build"] is True
    assert "9224" in refusal["hint"]
    assert "ELECTRON_RUN_AS_NODE" in refusal["hint"]
    assert "NAVIG_PERPLEXITY_LAUNCHER" in refusal["hint"]


# ── attach() ─────────────────────────────────────────────────────────────


def test_attach_explains_a_store_build_instead_of_saying_not_found(monkeypatch, tmp_path):
    store = tmp_path / "WindowsApps" / "PerplexityAI" / "app" / "Perplexity.exe"
    store.parent.mkdir(parents=True)
    store.write_bytes(b"MZ")
    monkeypatch.setattr(app, "find_port", lambda ports=app.DEFAULT_PORTS: None)
    monkeypatch.setattr(app, "find_exe", lambda: store)
    monkeypatch.setattr(app, "port_free", lambda port: True)
    result = app.launch(port=9224, wait_s=0.2)
    assert result["ok"] is False
    assert result.get("store_build") is True
    assert "Store (MSIX)" in result["error"] or "Store (MSIX)" in result["hint"]


def test_attach_uses_the_operators_launcher_when_the_port_opens(monkeypatch, tmp_path):
    launcher = tmp_path / "start-perplexity.ps1"
    launcher.write_text("param($port)", encoding="utf-8")
    monkeypatch.setenv("NAVIG_PERPLEXITY_LAUNCHER", str(launcher))
    monkeypatch.setattr(app, "find_port", lambda ports=app.DEFAULT_PORTS: None)
    monkeypatch.setattr(app, "find_exe", lambda: None)
    monkeypatch.setattr(app, "_running_pids", lambda: [])
    monkeypatch.setattr(app_launch, "launch_via", lambda path, port: {"ok": True})
    monkeypatch.setattr(app, "_wait_for_port", lambda port, wait_s: True)
    result = app.launch(port=9224, wait_s=0.2)
    assert result["ok"] is True
    assert result["launcher"] == str(launcher)


def test_the_electron_as_node_switch_is_stripped_for_the_spawn(monkeypatch):
    """ELECTRON_RUN_AS_NODE makes Electron run as Node: no window, no debug port."""
    monkeypatch.setenv("ELECTRON_RUN_AS_NODE", "1")
    monkeypatch.setenv("KEEP_ME", "yes")
    env = app.spawn_env()
    assert "ELECTRON_RUN_AS_NODE" not in env
    assert env.get("KEEP_ME") == "yes"


def test_a_port_held_by_another_browser_is_skipped(monkeypatch):
    held = {9224, 9222}
    monkeypatch.setattr(app, "port_free", lambda port: port not in held)
    assert app.free_port() == 9223


def test_no_free_port_keeps_the_requested_one(monkeypatch):
    monkeypatch.setattr(app, "port_free", lambda port: False)
    assert app.free_port() is None


# ── the Store build is found and started without the operator ────────────


class _Proc:
    pid = 1


class _Key:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, *exc):
        return False


def _fake_registry(monkeypatch, packages):
    import sys
    from types import SimpleNamespace

    def open_key(parent, name):
        return _Key(packages if parent == "HKCU" else packages[name])

    monkeypatch.setattr(app_launch.platform, "system", lambda: "Windows")
    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        HKEY_CURRENT_USER="HKCU", OpenKey=open_key,
        QueryInfoKey=lambda key: (len(key), 0, 0), EnumKey=lambda key, i: list(key)[i],
        QueryValueEx=lambda key, name: (key, 1)))


def test_the_newest_store_package_is_found(monkeypatch, tmp_path):
    packages = {"Other.App_1.0_x64__a": str(tmp_path)}
    for version in ("2026.9.1.0", "2026.12.31403.0", "2027.1.0.0"):
        name = f"PerplexityAI.PerplexityApp_{version}_x64__pub"
        packages[name] = str(tmp_path / version)
        if version != "2027.1.0.0":  # registered but its files are gone
            (tmp_path / version / "app").mkdir(parents=True)
            (tmp_path / version / "app" / "Perplexity.exe").write_bytes(b"")
    _fake_registry(monkeypatch, packages)
    assert _REAL_STORE_EXE() == tmp_path / "2026.12.31403.0" / "app" / "Perplexity.exe"


def test_no_store_package_is_none(monkeypatch):
    _fake_registry(monkeypatch, {})
    assert _REAL_STORE_EXE() is None


def test_a_question_starts_a_closed_app(monkeypatch):
    import sys
    from types import SimpleNamespace

    from navig_perplexity import driver

    monkeypatch.delenv("NAVIG_PERPLEXITY_AUTOSTART")
    monkeypatch.setattr(app, "is_running", lambda: False)
    monkeypatch.setattr(app, "launch", lambda: {"ok": True, "port": 9999})
    waited, connected = [], []
    monkeypatch.setattr(app, "wait_for_window", lambda port: waited.append(port) or True)
    pw = SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connected.append), stop=lambda: None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(
        sync_playwright=lambda: SimpleNamespace(start=lambda: pw)))
    d = driver.Driver.__new__(driver.Driver)
    d.port, d._pw, d._page, d._browser = None, None, None, None
    d.attach()
    assert waited == [9999] and connected == ["http://127.0.0.1:9999"]


@pytest.mark.parametrize("running, autostart", [(True, "1"), (False, "0")])
def test_an_open_app_or_an_opt_out_is_never_launched(monkeypatch, running, autostart):
    from navig_perplexity import driver

    monkeypatch.setenv("NAVIG_PERPLEXITY_AUTOSTART", autostart)
    monkeypatch.setattr(app, "is_running", lambda: running)
    monkeypatch.setattr(app, "launch", lambda: pytest.fail("must not launch"))
    monkeypatch.setattr(app, "status", lambda: {"state": "x", "hint": "h"})
    d = driver.Driver.__new__(driver.Driver)
    d.port = None
    with pytest.raises(driver.DriverError):
        d.attach()


def test_a_busy_default_port_moves_to_a_free_one(monkeypatch, tmp_path):
    exe = tmp_path / "Perplexity.exe"
    exe.write_bytes(b"")
    spawned = {}
    monkeypatch.setattr(app, "find_port", lambda *a, **k: None)
    monkeypatch.setattr(app, "is_running", lambda: False)
    monkeypatch.setattr(app, "find_exe", lambda: exe)
    monkeypatch.setattr(app, "port_free", lambda port: port == 9230)
    monkeypatch.setattr(app, "free_port", lambda *a, **k: 9230)
    monkeypatch.setattr(app, "port_is_app", lambda port, **k: port == 9230)
    monkeypatch.setattr(app.subprocess, "Popen",
                        lambda args, **kw: spawned.update(args=args, env=kw["env"]) or _Proc())
    result = app.launch()
    assert result["ok"] and result["port"] == 9230, result
    assert spawned["args"][1] == "--remote-debugging-port=9230"
    assert spawned["env"][app._PORT_ENV] == "9230"
