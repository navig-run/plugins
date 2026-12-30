"""CLI contract tests — exit codes and machine-readable output."""
from __future__ import annotations

import json
import os

from typer.testing import CliRunner

from navig_proc.commands.proc import proc_app

runner = CliRunner()


def test_status_json() -> None:
    result = runner.invoke(proc_app, ["status", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["psutil"]


def test_top_json() -> None:
    result = runner.invoke(proc_app, ["top", "--json", "-n", "3"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert 0 < len(payload) <= 3


def test_ports_json() -> None:
    result = runner.invoke(proc_app, ["ports", "--json"])
    assert result.exit_code == 0, result.output
    assert isinstance(json.loads(result.stdout), list)


def test_explain_self() -> None:
    result = runner.invoke(proc_app, ["explain", str(os.getpid()), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["pid"] == os.getpid()


def test_explain_missing_exits_nonzero() -> None:
    result = runner.invoke(proc_app, ["explain", "definitely-not-a-process-xyz"])
    assert result.exit_code != 0


def test_capture_bad_path_exits_nonzero() -> None:
    result = runner.invoke(proc_app, ["capture", "--path", "Z:\\nope-navig"])
    assert result.exit_code != 0


def test_watch_short_run() -> None:
    result = runner.invoke(proc_app, ["watch", "--duration", "0.4", "--interval", "0.2", "--json"])
    assert result.exit_code == 0


def test_snapshot_and_diff(tmp_path) -> None:
    before, after = tmp_path / "a.json", tmp_path / "b.json"
    for path in (before, after):
        result = runner.invoke(proc_app, ["snapshot", "--out", str(path)])
        assert result.exit_code == 0, result.output
    result = runner.invoke(proc_app, ["diff", str(before), str(after), "--json"])
    assert result.exit_code == 0, result.output


def test_startup_json_survives_protected_paths() -> None:
    """Regression: a protected service path must not crash the inventory (WinError 5)."""
    result = runner.invoke(proc_app, ["startup", "--no-tasks", "--json"])
    assert result.exit_code == 0, result.output
    assert isinstance(json.loads(result.stdout), list)


def test_audit_json(monkeypatch, tmp_path) -> None:
    """One real process and two known autostart entries: auditing the whole machine takes minutes."""
    import os

    from navig_proc.commands import proc
    from navig_proc.startup import StartupEntry

    plain = tmp_path / "plain.exe"
    plain.write_bytes(b"not signed")
    mine = [row for row in proc.process_rows(sample=0.0) if row.pid == os.getpid()]
    targets = {"gone": str(tmp_path / "gone.exe"), "plain": str(plain)}
    entries = [StartupEntry("registry", name, target, "Run") for name, target in targets.items()]
    monkeypatch.setattr(proc, "process_rows", lambda **_: mine)
    monkeypatch.setattr(proc, "startup_collect", lambda **_: entries)
    monkeypatch.setattr(proc, "entry_target", lambda entry: targets[entry.name])
    result = runner.invoke(proc_app, ["audit", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["processes"] == 1
    assert {i["name"]: i["issue"] for i in payload["startup_issues"]} == {"gone": "missing", "plain": "unsigned"}
