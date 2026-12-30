"""`navig ahk install` exits 0 only when AutoHotkey v2 is actually present.

It used to print install instructions — or, with `--portable`, announce "Installing
portable AHKv2 to ~/.navig/tools/ahk/" and install nothing — and exit 0 either way, so
`navig ahk install && navig ahk run …` carried on without AutoHotkey.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import navig_ahk.commands.ahk as ahk

runner = CliRunner()


def _adapter(detected: bool):
    status = SimpleNamespace(
        detected=detected,
        version="2.0.18",
        executable_path=r"C:\Program Files\AutoHotkey\v2\AutoHotkey64.exe",
        detection_method="registry",
    )
    return SimpleNamespace(
        get_status=lambda: status,
        get_install_instructions=lambda: "Download AutoHotkey v2 and run the installer.",
    )


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(ahk.sys, "platform", "win32")


def test_present_exits_zero(windows, monkeypatch) -> None:
    monkeypatch.setattr(ahk, "_get_adapter", lambda: _adapter(detected=True))
    result = runner.invoke(ahk.ahk_app, ["install"])
    assert result.exit_code == 0, result.output
    assert "already installed" in result.output


def test_missing_prints_the_steps_and_exits_nonzero(windows, monkeypatch) -> None:
    monkeypatch.setattr(ahk, "_get_adapter", lambda: _adapter(detected=False))
    result = runner.invoke(ahk.ahk_app, ["install"])
    assert result.exit_code == 1
    assert "Download AutoHotkey v2" in result.output


def test_portable_does_not_claim_to_install(windows, monkeypatch) -> None:
    monkeypatch.setattr(ahk, "_get_adapter", lambda: _adapter(detected=False))
    result = runner.invoke(ahk.ahk_app, ["install", "--portable"])
    assert result.exit_code == 1
    assert "Installing portable" not in result.output
    assert "autohotkey.com" in result.output
