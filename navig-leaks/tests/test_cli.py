"""CLI surface: every advertised command resolves, and every failure exits non-zero.

A command that prints ✗ and exits 0 makes `navig leaks add … && next-step` run the next
step on a failed import. These tests pin the exit codes.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import tomllib
from typer.testing import CliRunner

from navig_leaks.commands.leaks import credsearch_app, leaks_app

runner = CliRunner()

COMMANDS = [
    "init", "status", "add", "check", "search", "exposure", "sources", "stats",
    "report", "jobs", "verify", "compact", "doctor", "backup", "lock", "unlock", "key",
]


def _run(*args: str, input_text: str | None = None):
    return runner.invoke(leaks_app, list(args), input=input_text, catch_exceptions=False)


def test_every_advertised_command_resolves():
    result = runner.invoke(leaks_app, ["--help"])
    assert result.exit_code == 0
    help_text = result.output
    missing = [command for command in COMMANDS if command not in help_text]
    assert not missing, f"commands missing from `navig leaks --help`: {missing}"


def test_no_args_shows_help():
    result = runner.invoke(leaks_app, [])
    assert result.exit_code in {0, 2}
    assert "init" in result.output


def test_missing_path_exits_2(isolated_home):
    result = _run("add", "C:/definitely/not/here")
    assert result.exit_code == 2
    assert "no such path" in result.output


def test_missing_container_exits_2(isolated_home, tmp_path: Path):
    result = _run("status", "--db", str(tmp_path / "absent.csdb"))
    assert result.exit_code == 2
    assert "no container at" in result.output


def test_wrong_passphrase_exits_1(isolated_home, tmp_path: Path, monkeypatch, passphrase: str):
    from navig_leaks.container import Container

    path = tmp_path / "l.csdb"
    Container.create(path, passphrase).close()
    monkeypatch.setenv("NAVIG_LEAKS_PASSPHRASE", "the-wrong-one")
    result = _run("status", "--db", str(path))
    assert result.exit_code == 1
    assert "could not open" in result.output


def test_init_status_check_round_trip(isolated_home, tmp_path: Path, passphrase: str):
    db = tmp_path / "cli.csdb"
    result = _run("init", "--db", str(db), "--passphrase-stdin", input_text=passphrase + "\n")
    assert result.exit_code == 0, result.output
    assert db.is_file()

    result = _run("status", "--db", str(db), "--passphrase-stdin", "--json",
                  input_text=passphrase + "\n")
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert "4." in payload["cipher"], "the cipher field reports the SQLCipher library version"
    assert payload["records"] == 0


def test_init_refuses_a_short_passphrase(isolated_home, tmp_path: Path):
    result = _run("init", "--db", str(tmp_path / "x.csdb"), "--passphrase-stdin",
                  input_text="short\n")
    assert result.exit_code == 1
    assert "at least 12" in result.output


def test_init_json_reports_the_kdf(isolated_home, tmp_path: Path, passphrase: str):
    db = tmp_path / "j.csdb"
    result = _run("init", "--db", str(db), "--passphrase-stdin", "--json",
                  input_text=passphrase + "\n")
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["kdf"] == "pbkdf2"
    assert payload["schema_version"] >= 1


def test_check_refuses_two_stdin_consumers(isolated_home, tmp_path: Path, passphrase: str):
    db = tmp_path / "c.csdb"
    _run("init", "--db", str(db), "--passphrase-stdin", input_text=passphrase + "\n")
    result = _run("check", "--email-stdin", "--passphrase-stdin", "--db", str(db),
                  input_text=passphrase + "\n")
    assert result.exit_code == 2
    assert "cannot read both the passphrase and the subject from stdin" in result.output


def test_report_refuses_unredacted(isolated_home, tmp_path: Path, passphrase: str):
    db = tmp_path / "r.csdb"
    _run("init", "--db", str(db), "--passphrase-stdin", input_text=passphrase + "\n")
    result = _run("report", "--summary", "--no-redacted", "--db", str(db),
                  "--passphrase-stdin", input_text=passphrase + "\n")
    assert result.exit_code == 2
    assert "redacted by design" in result.output


def test_doctor_runs_and_reports_the_cipher(isolated_home):
    result = _run("doctor", "--json")
    assert result.exit_code in {0, 1}
    payload = json.loads(result.output)
    names = {check["check"] for check in payload["checks"]}
    assert {"sqlcipher3", "sqlcipher_version", "fts5", "safe_destination"} <= names
    cipher = next(check for check in payload["checks"] if check["check"] == "sqlcipher_version")
    assert "SQLCipher" in cipher["detail"]


def test_credsearch_is_a_deprecated_alias_not_a_shadow():
    result = runner.invoke(credsearch_app, ["--help"])
    assert result.exit_code == 0
    assert "DEPRECATED" in result.output.upper()
    # It exposes the same tree, so old muscle memory keeps working.
    assert "add" in result.output and "check" in result.output


def test_entry_points_and_mode_are_declared():
    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert pyproject["tool"]["navig"]["mode"] == "standalone"
    commands = pyproject["project"]["entry-points"]["navig.commands"]
    assert commands["leaks"].endswith("leaks_app")
    assert "credsearch" in commands
    plugins = pyproject["project"]["entry-points"]["navig.plugins"]
    assert plugins["leaks"].endswith("plugin")
    assert pyproject["project"]["scripts"]["navig-leaks"].endswith("cli:main")


def test_leaks_does_not_collide_with_a_core_command():
    """`leaks` must not already be a core CLI name; `cred` must stay the Vault's alias."""
    registration = (
        Path(__file__).resolve().parents[3] / "core" / "navig" / "cli" / "registration.py"
    )
    if not registration.is_file():
        pytest.skip("core registration not present in this checkout")
    text = registration.read_text(encoding="utf-8")
    assert '"leaks"' not in text, "a core command already claims `leaks`"
    assert '"cred": ("navig.commands.vault"' in text


def test_plugin_register_never_raises_without_navig(monkeypatch):
    from navig_leaks import plugin

    monkeypatch.setattr(plugin, "_REGISTERED", False)
    plugin.register()          # navig IS installed here; the point is that it cannot raise
    assert plugin._REGISTERED is True


def test_api_contract_is_json_serialisable(opened):
    from navig_leaks import api

    for payload in (api.status(opened), api.library(opened), api.integrity(opened),
                    api.exposure_summary(opened)):
        json.dumps(payload)     # raises if a bytes/blob leaked into the contract


def test_a_report_never_replaces_the_container_or_a_file(isolated_home, tmp_path: Path, monkeypatch, passphrase: str):
    from navig_leaks.container import Container

    db = tmp_path / "l.csdb"
    Container.create(db, passphrase).close()
    monkeypatch.setenv("NAVIG_LEAKS_PASSPHRASE", passphrase)
    before = db.read_bytes()[:64]
    assert _run("report", "--db", str(db), "--out", str(db), "--force").exit_code != 0
    assert db.read_bytes()[:64] == before
    out = tmp_path / "r.md"
    out.write_text("notes", encoding="utf-8")
    assert _run("report", "--db", str(db), "--out", str(out)).exit_code != 0
    assert out.read_text(encoding="utf-8") == "notes"
    assert _run("report", "--db", str(db), "--out", str(out), "--force").exit_code == 0
    assert out.read_text(encoding="utf-8") != "notes"
