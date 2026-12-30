"""Two concurrent `cdp new` calls must never end up on one browser.

Measured 2026-12-10: two `navig cdp new --headless` calls started together both found 9223
free, both launched on it, and both reported ``ok`` on 9223 — the second browser could not
bind, but the port answered (the first browser), so two os-harness-shot batches drove one
browser and refused each other's pages. The loser also recorded its PID under the winner's
port. Now `cdp new` launches on port 0 and reads the port from its OWN profile's
DevToolsActivePort file.

These stub ``subprocess.Popen`` (writing the file the way Chromium does) and the CDP probe,
so no browser is started.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from navig_browser import cdp_actions
from navig_browser import targets as t


class _Proc:
    pid = 4242

    def terminate(self) -> None:
        self.terminated = True


@pytest.fixture
def launch_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    exe = tmp_path / "chrome.exe"
    exe.write_text("", encoding="utf-8")
    seen: dict = {"exe": str(exe), "recorded": [], "argv": None, "bind": 61234, "proc": _Proc()}

    def fake_popen(args, **kwargs):  # noqa: ANN001, ARG001
        seen["argv"] = args
        udd = next(a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir="))
        if seen["bind"] is not None:  # what Chromium writes once DevTools is listening
            Path(udd, "DevToolsActivePort").write_text(
                f"{seen['bind']}\n/devtools/browser/abc\n", encoding="utf-8")
        return seen["proc"]

    def fake_probe(port, timeout=1.0):  # noqa: ANN001, ARG001
        return t.CDPTarget(port=port, browser="Chrome/158", endpoint=f"http://127.0.0.1:{port}")

    monkeypatch.setattr(t.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(t, "probe_port", fake_probe)
    monkeypatch.setattr(t, "_debug_browser_pids", lambda *a, **k: [])
    monkeypatch.setattr(t, "record_launched", lambda port, *a, **k: seen["recorded"].append(port))
    monkeypatch.setattr(t, "LAUNCH_WAIT_S", 0.5)
    return seen


def test_port_zero_returns_and_records_the_port_this_profile_bound(launch_env: dict, tmp_path: Path) -> None:
    udd = tmp_path / "udd"
    udd.mkdir()
    target = t.launch_with_cdp(launch_env["exe"], 0, user_data_dir=str(udd))
    assert target is not None
    assert "--remote-debugging-port=0" in launch_env["argv"]
    assert target.port == 61234
    # Recorded under the REAL port, never under 0 — `cdp stop --port 61234` must find it.
    assert launch_env["recorded"] == [61234]


def test_a_stale_port_file_from_a_reused_profile_is_never_trusted(launch_env: dict, tmp_path: Path) -> None:
    udd = tmp_path / "named"
    udd.mkdir()
    (udd / "DevToolsActivePort").write_text("9999\n/devtools/browser/old\n", encoding="utf-8")
    launch_env["bind"] = None  # this run's browser never comes up
    assert t.launch_with_cdp(launch_env["exe"], 0, user_data_dir=str(udd)) is None
    assert launch_env["recorded"] == []  # 9999 was the LAST run's port — not ours
    assert getattr(launch_env["proc"], "terminated", False)


def test_port_zero_without_a_profile_refuses_before_launching(launch_env: dict) -> None:
    assert t.launch_with_cdp(launch_env["exe"], 0, user_data_dir=None) is None
    assert launch_env["argv"] is None


def test_cdp_new_without_a_port_asks_for_port_zero_and_reports_the_bound_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    asked: dict = {}

    def fake_launch(app, port, *, user_data_dir=None, extra_args=None):  # noqa: ANN001, ARG001
        asked["port"] = port
        return t.CDPTarget(port=61234, browser="Chrome/158", endpoint="http://127.0.0.1:61234")

    monkeypatch.setattr(t, "launch_with_cdp", fake_launch)
    monkeypatch.setattr(t, "new_session_profile_dir", lambda name=None: str(tmp_path / "s1"))
    monkeypatch.setattr(t, "find_free_port", lambda *a, **k: pytest.fail("must not pick a port"))
    result = cdp_actions.new("chrome", headless=True)
    assert asked["port"] == 0
    assert result["ok"] is True
    assert result["port"] == 61234
    assert result["hint"] == "target it with --port 61234"


def test_two_session_dirs_made_in_the_same_millisecond_differ(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("navig_sdk.host.config_dir", lambda: tmp_path)
    monkeypatch.setattr(t.time, "time", lambda: 1_796_918_578.401)
    assert t.new_session_profile_dir() != t.new_session_profile_dir()


def test_an_explicit_port_another_browser_serves_is_refused_before_launching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """`cdp new --port N` with N already serving CDP used to return THAT browser as ours."""
    monkeypatch.setattr(t, "probe_port", lambda port, timeout=1.0: t.CDPTarget(
        port=port, browser="Chrome/158", endpoint=f"http://127.0.0.1:{port}"))
    monkeypatch.setattr(t, "launch_with_cdp", lambda *a, **k: pytest.fail("must not launch"))
    monkeypatch.setattr(t, "new_session_profile_dir", lambda name=None: pytest.fail("no profile"))
    result = cdp_actions.new("chrome", port=9333, headless=True)
    assert result["ok"] is False
    assert result["port"] == 9333
    assert "already serves a debug browser" in result["error"]


def test_an_explicit_port_that_cannot_be_bound_is_refused_before_launching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(t, "probe_port", lambda port, timeout=1.0: None)
    monkeypatch.setattr(t, "port_is_bindable", lambda port: False)
    monkeypatch.setattr(t, "launch_with_cdp", lambda *a, **k: pytest.fail("must not launch"))
    result = cdp_actions.new("chrome", port=9200, headless=True)
    assert result["ok"] is False
    assert "cannot be bound" in result["error"]


def test_a_free_explicit_port_is_launched_on_as_asked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    asked: dict = {}
    monkeypatch.setattr(t, "probe_port", lambda port, timeout=1.0: None)
    monkeypatch.setattr(t, "port_is_bindable", lambda port: True)
    monkeypatch.setattr(t, "new_session_profile_dir", lambda name=None: str(tmp_path / "s2"))

    def fake_launch(app, port, *, user_data_dir=None, extra_args=None):  # noqa: ANN001, ARG001
        asked["port"] = port
        return t.CDPTarget(port=port, browser="Chrome/158", endpoint=f"http://127.0.0.1:{port}")

    monkeypatch.setattr(t, "launch_with_cdp", fake_launch)
    result = cdp_actions.new("chrome", port=9444, headless=True)
    assert asked["port"] == 9444
    assert result["ok"] is True and result["port"] == 9444
