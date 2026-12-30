"""The agent's log is UTF-8 end to end, whatever the host locale.

`cmd_start` opens agent.log as UTF-8, but the agent writes through its OWN stdout, whose
encoding follows the child's locale — under cp1251 the startup em dash lands as a
non-UTF-8 byte and `navig-mini logs` (a strict UTF-8 read) raised UnicodeDecodeError.
Every launch path now pins the child to UTF-8, and `cmd_logs` tolerates a legacy log.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def cli():
    return _load("_navig_mini_cli_utf8", ROOT / "navig_mini" / "cli.py")


def test_start_spawns_the_agent_with_utf8_stdio(cli, tmp_path, monkeypatch):
    seen = {}

    def fake_popen(argv, **kw):
        seen.update(kw)
        kw["stdout"].close()

    monkeypatch.setattr(cli, "_ping", lambda *_a, **_k: None)
    monkeypatch.setattr(cli.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cli.time, "sleep", lambda *_a: None)
    cli.cmd_start(str(tmp_path), "python3", {})

    assert seen["env"]["PYTHONIOENCODING"] == "utf-8"
    assert seen["env"]["PYTHONUTF8"] == "1"


def test_logs_tolerates_a_non_utf8_log(cli, tmp_path, capsys):
    (tmp_path / "agent.log").write_bytes("[navig-mini] v1 \u2014 box\n".encode("cp1251"))
    cli.cmd_logs(str(tmp_path))  # must not raise UnicodeDecodeError
    assert "[navig-mini] v1" in capsys.readouterr().out


def test_cron_entries_pin_utf8(tmp_path, monkeypatch):
    install = _load("_navig_mini_install_utf8", ROOT / "install.py")
    written = {}

    def fake_check_output(*_a, **_k):
        raise install.subprocess.CalledProcessError(1, "crontab")

    def fake_run(argv, input=None, **_k):
        written["crontab"] = input

    monkeypatch.setattr(install.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(install.subprocess, "run", fake_run)
    install.setup_cron(str(tmp_path), "python3")

    lines = [ln for ln in written["crontab"].splitlines() if ln.strip()]
    assert len(lines) == 2
    assert all("PYTHONIOENCODING=utf-8" in ln for ln in lines)
