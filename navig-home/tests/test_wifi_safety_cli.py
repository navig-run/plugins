"""`navig home wifi doctor|restore` and the safety flags on join/leave."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from navig_home import wifi, wifi_safety
from navig_home.commands.home import app
from navig_home.errors import NotConfigured
from navig_home.providers.base import ProviderError

runner = CliRunner()
README = Path(__file__).resolve().parents[1] / "README.md"


def _healthy() -> dict:
    return {
        "ok": True, "healthy": True, "fix_mode": False, "fixes_applied": [],
        "internet": True,
        "default_route": {"interface": "Ethernet 2", "metric": 25,
                          "next_hop": "192.0.2.1"},
        "adapter_count": 2, "wifi_interface": "Wi-Fi", "profiles": ["GuestIoT"],
        "state": {}, "checked_at": "2026-10-22T00:00:00+00:00",
        "findings": [
            {"id": "default_route", "severity": "ok",
             "detail": "via Ethernet 2 (metric 25)", "next": ""},
            {"id": "internet", "severity": "ok", "detail": "internet probe succeeded",
             "next": ""},
            {"id": "manual_profile", "severity": "info",
             "detail": "manual profile 'GuestIoT' is present (connectionMode is manual)",
             "next": "forget it in Settings"},
        ],
    }


def _risky() -> dict:
    payload = _healthy()
    payload["healthy"] = False
    payload["internet"] = False
    payload["findings"] = [{"id": "internet", "severity": "risk",
                            "detail": "internet probe failed",
                            "next": "restore the Ethernet link"}]
    return payload


def test_wifi_help_lists_doctor_and_restore():
    result = runner.invoke(app, ["wifi", "--help"])
    assert result.exit_code == 0
    assert "doctor" in result.output
    assert "restore" in result.output
    assert "join" in result.output


def test_join_help_lists_the_safety_flags():
    result = runner.invoke(app, ["wifi", "join", "--help"])
    assert result.exit_code == 0
    for flag in ("--force", "--allow-no-internet", "--keep"):
        assert flag in result.output


def test_doctor_json_healthy_exit_zero(monkeypatch):
    monkeypatch.setattr(wifi_safety, "doctor", lambda fix=False: _healthy())
    result = runner.invoke(app, ["wifi", "doctor", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["healthy"] is True
    assert payload["internet"] is True


def test_doctor_risk_exits_one(monkeypatch):
    monkeypatch.setattr(wifi_safety, "doctor", lambda fix=False: _risky())
    result = runner.invoke(app, ["wifi", "doctor", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["healthy"] is False
    text = runner.invoke(app, ["wifi", "doctor"])
    assert text.exit_code == 1
    assert "internet probe failed" in text.output


def test_doctor_text_table_lists_checks(monkeypatch):
    monkeypatch.setattr(wifi_safety, "doctor", lambda fix=False: _healthy())
    result = runner.invoke(app, ["wifi", "doctor"])
    assert result.exit_code == 0, result.output
    assert "default_route" in result.output
    assert "manual_profile" in result.output
    assert "network looks healthy" in result.output


def test_doctor_fix_flag_is_forwarded(monkeypatch):
    seen: list[bool] = []

    def fake_doctor(fix=False):
        seen.append(fix)
        payload = _healthy()
        payload["fix_mode"] = fix
        payload["fixes_applied"] = [{"id": "state",
                                     "action": "cleared stale wifi-state.json"}]
        return payload

    monkeypatch.setattr(wifi_safety, "doctor", fake_doctor)
    result = runner.invoke(app, ["wifi", "doctor", "--fix"])
    assert result.exit_code == 0
    assert seen == [True]
    assert "fixed: cleared stale wifi-state.json" in result.output


def test_doctor_unavailable_is_exit_two(monkeypatch):
    def broken(fix=False):
        raise NotConfigured("not Windows", "use the platform tools")

    monkeypatch.setattr(wifi_safety, "doctor", broken)
    result = runner.invoke(app, ["wifi", "doctor"])
    assert result.exit_code == 2


def test_join_cli_forwards_the_safety_flags(monkeypatch):
    captured: dict = {}

    def fake_join(ssid, **kwargs):
        captured.update({"ssid": ssid, **kwargs})
        return {"ok": True, "ssid": ssid, "kind": "guest",
                "subnet": "198.51.100.0/24", "metric": 9000,
                "internet": True, "warnings": [],
                "route_moved": False}

    monkeypatch.setattr(wifi, "join", fake_join)
    result = runner.invoke(app, ["wifi", "join", "GuestIoT", "--force",
                                 "--allow-no-internet", "--keep"])
    assert result.exit_code == 0, result.output
    assert captured["ssid"] == "GuestIoT"
    assert captured["force"] is True
    assert captured["allow_no_internet"] is True
    assert captured["keep"] is True
    assert isinstance(captured["safety"], wifi_safety.WifiSafety)


def test_join_cli_prints_warnings_and_route_movement(monkeypatch):
    def fake_join(ssid, **kwargs):
        return {"ok": True, "ssid": ssid, "kind": "guest",
                "subnet": "198.51.100.0/24", "metric": 9000,
                "internet": True, "route_moved": True,
                "warnings": ["default route moved from Ethernet 2 to Wi-Fi"]}

    monkeypatch.setattr(wifi, "join", fake_join)
    result = runner.invoke(app, ["wifi", "join", "GuestIoT"])
    assert result.exit_code == 0
    assert "default route moved" in result.output
    assert "no longer on Ethernet" in result.output


def test_join_cli_rollback_is_exit_one(monkeypatch):
    def fake_join(ssid, **kwargs):
        raise ProviderError("joined 'GuestIoT', internet was lost within 2.4s — rolled back",
                            "disconnected, deleted profile, restored metric")

    monkeypatch.setattr(wifi, "join", fake_join)
    result = runner.invoke(app, ["wifi", "join", "GuestIoT"])
    assert result.exit_code == 1
    assert "rolled back" in result.output
    assert "restored metric" in result.output


def test_leave_cli_reports_profiles_metric_and_internet(monkeypatch):
    monkeypatch.setattr(wifi, "leave", lambda **kwargs: {
        "ok": True, "ssid": "GuestIoT", "profiles_deleted": ["NAVIG-GuestIoT"],
        "restored_metric": "automatic", "internet": True, "warnings": []})
    result = runner.invoke(app, ["wifi", "leave"])
    assert result.exit_code == 0
    assert "NAVIG-GuestIoT" in result.output
    assert "metric restored to automatic" in result.output
    assert "internet verified" in result.output


def test_restore_cli_is_the_leave_alias(monkeypatch):
    seen: list[dict] = []

    def fake_leave(**kwargs):
        seen.append(kwargs)
        return {"ok": True, "ssid": "GuestIoT", "profiles_deleted": [],
                "restored_metric": None, "internet": True, "warnings": []}

    monkeypatch.setattr(wifi, "leave", fake_leave)
    result = runner.invoke(app, ["wifi", "restore"])
    assert result.exit_code == 0
    assert seen
    assert any(isinstance(value, wifi_safety.WifiSafety)
               for value in seen[0].values())


def test_leave_cli_warns_when_internet_is_down(monkeypatch):
    monkeypatch.setattr(wifi, "leave", lambda **kwargs: {
        "ok": True, "ssid": "GuestIoT", "profiles_deleted": ["NAVIG-GuestIoT"],
        "restored_metric": 25, "internet": False,
        "warnings": ["internet is not reachable after leaving"]})
    result = runner.invoke(app, ["wifi", "leave"])
    assert result.exit_code == 0
    assert "internet is not reachable" in result.output


# ── README contract ────────────────────────────────────────────────────


def test_readme_documents_never_lose_internet():
    text = README.read_text(encoding="utf-8")
    assert "## Never lose internet" in text
    assert "navig home wifi doctor" in text
    assert "navig home wifi restore" in text
    assert "--allow-no-internet" in text
    assert "--force" in text
    assert "HomeNet" in text
    assert "rollback" in text.lower() or "rolled back" in text.lower()
    assert "Get-NetAdapter" in text
    assert "Set-NetIPInterface" in text
    assert "manual" in text.lower()


def test_readme_uses_documentation_addresses_only():
    text = README.read_text(encoding="utf-8")
    for real in ("192.168.1.", "192.168.144.", "192.168.5.", "192.168.241."):
        assert real not in text
    assert "192.0.2." in text
