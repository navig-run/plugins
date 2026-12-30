"""``install --force`` redetects; a working AutoHotkey is still a success."""

from __future__ import annotations

from types import SimpleNamespace

from typer.testing import CliRunner

from navig_ahk.commands import ahk


def test_force_redetects_and_succeeds_when_present(monkeypatch) -> None:
    calls: list[str] = []
    adapter = SimpleNamespace(
        refresh_detection=lambda: calls.append("refresh"),
        get_status=lambda: SimpleNamespace(detected=True, version="2.0", executable_path="x",
                                           detection_method="path"),
    )
    monkeypatch.setattr(ahk.sys, "platform", "win32")
    monkeypatch.setattr(ahk, "_get_adapter", lambda: adapter)
    result = CliRunner().invoke(ahk.ahk_app, ["install", "--force"])
    assert result.exit_code == 0, result.output
    assert calls == ["refresh"]
