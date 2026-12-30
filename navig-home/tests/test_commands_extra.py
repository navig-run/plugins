"""CLI coverage for the new surfaces: scan networks, router, wifi, projector, somneo, wake."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from navig_home import discovery, inventory, paths, router as router_mod, wake as wake_mod
from navig_home.commands import home as home_cmd
from navig_home.commands import router as router_cmd
from navig_home.commands.home import app
from navig_home.inventory import Device
from navig_home.providers import pjlink, somneo
from navig_home.providers.base import ProviderError

runner = CliRunner()


def _invoke(*args: str):
    return runner.invoke(app, list(args))


def _add(**overrides) -> Device:
    data = {
        "id": "desk-lamp",
        "name": "Desk lamp",
        "room": "office",
        "kind": "light",
        "provider": "manual",
        "capabilities": ["power", "brightness"],
    }
    data.update(overrides)
    device = Device(**data)
    inventory.add(device, replace=True)
    return device


def _snapshot() -> router_mod.RouterSnapshot:
    return router_mod.RouterSnapshot(
        router="http://192.0.2.1/",
        leases=(
            router_mod.Lease(ip="192.0.2.12", mac="40:A9:CF:E8:34:D4",
                             hostname="Android", active=True, pool="default"),
            router_mod.Lease(ip="198.51.100.28", mac="30:C9:22:41:74:B0",
                             hostname="Levoit-Purifier", active=True, pool="guest"),
        ),
        hosts=(router_mod.RouterHost(mac="40:A9:CF:E8:34:D4", name="Android",
                                     ipv4="192.0.2.12", active=True,
                                     interface="vap5g0priv0"),),
        pools=("default", "guest"),
    )


# ── scan: multi-subnet ───────────────────────────────────────────────────


def _fake_host(ip: str = "198.51.100.28") -> discovery.Host:
    host = discovery.Host(ip=ip, mac="30:C9:22:41:74:B0", vendor="Espressif",
                          online=True, kind="purifier", protocol="ha")
    host.services.append(discovery.Service(name="home-assistant", port=8123,
                                           protocol="tcp"))
    return host


def test_scan_json_covers_router_subnets_and_networks(monkeypatch):
    captured: dict = {}

    def fake_scan_many(subnets, **kwargs):
        captured["subnets"] = list(subnets)
        return [_fake_host()]

    monkeypatch.setattr(home_cmd.discovery, "default_subnet", lambda: "192.0.2.0/24")
    monkeypatch.setattr(home_cmd.discovery, "scan_many", fake_scan_many)
    monkeypatch.setattr(home_cmd.router_module, "detect_networks", lambda: {
        "available": True,
        "subnets": ["192.0.2.0/24", "198.51.100.0/24"],
        "networks": [router_mod.Network(kind="guest", ssid="GuestIoT",
                                        subnet="198.51.100.0/24",
                                        passphrase="never-printed")],
    })
    result = _invoke("scan", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert captured["subnets"] == ["192.0.2.0/24", "198.51.100.0/24"]
    assert payload["subnets"] == ["192.0.2.0/24", "198.51.100.0/24"]
    assert payload["router"] is True
    assert payload["router_networks"][0]["ssid"] == "GuestIoT"
    assert "never-printed" not in json.dumps(payload)
    assert payload["hosts"][0]["ip"] == "198.51.100.28"


def test_scan_text_announces_the_guest_network(monkeypatch):
    monkeypatch.setattr(home_cmd.discovery, "default_subnet", lambda: "192.0.2.0/24")
    monkeypatch.setattr(home_cmd.discovery, "scan_many",
                        lambda subnets, **kwargs: [_fake_host()])
    monkeypatch.setattr(home_cmd.router_module, "detect_networks", lambda: {
        "available": True,
        "subnets": ["192.0.2.0/24", "198.51.100.0/24"],
        "networks": [router_mod.Network(kind="guest", ssid="GuestIoT",
                                        subnet="198.51.100.0/24")],
    })
    result = _invoke("scan")
    assert result.exit_code == 0, result.output
    assert "guest/IoT network detected" in result.output
    assert "GuestIoT" in result.output
    assert "198.51.100.0/24" in result.output


def test_explicit_subnets_are_scanned_in_order(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(home_cmd.discovery, "scan_many",
                        lambda subnets, **kwargs: captured.update(subnets=list(subnets))
                        or [_fake_host()])
    monkeypatch.setattr(home_cmd.router_module, "detect_networks",
                        lambda: (_ for _ in ()).throw(
                            AssertionError("router lookup should not run")))
    result = _invoke("scan", "--subnet", "192.0.2.0/24",
                     "--subnet", "198.51.100.0/24", "--json")
    assert result.exit_code == 0, result.output
    assert captured["subnets"] == ["192.0.2.0/24", "198.51.100.0/24"]


def test_no_all_subnets_skips_the_router(monkeypatch):
    monkeypatch.setattr(home_cmd.discovery, "default_subnet", lambda: "192.0.2.0/24")
    monkeypatch.setattr(home_cmd.discovery, "scan_many",
                        lambda subnets, **kwargs: [_fake_host()])
    monkeypatch.setattr(home_cmd.router_module, "detect_networks",
                        lambda: (_ for _ in ()).throw(
                            AssertionError("router lookup should not run")))
    result = _invoke("scan", "--no-all-subnets", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["subnets"] == ["192.0.2.0/24"]


def test_scan_says_when_router_networks_are_unavailable(monkeypatch):
    monkeypatch.setattr(home_cmd.discovery, "default_subnet", lambda: "192.0.2.0/24")
    monkeypatch.setattr(home_cmd.discovery, "scan_many", lambda subnets, **kwargs: [])
    monkeypatch.setattr(home_cmd.router_module, "detect_networks", lambda: {
        "available": False, "reason": "no password", "hint": "router login"})
    result = _invoke("scan")
    assert result.exit_code == 0
    assert "router networks unavailable" in result.output


def test_scan_with_no_target_exits_2(monkeypatch):
    monkeypatch.setattr(home_cmd.discovery, "default_subnet", lambda: "")
    monkeypatch.setattr(home_cmd.router_module, "detect_networks", lambda: {
        "available": False, "reason": "no password"})
    result = _invoke("scan")
    assert result.exit_code == 2
    assert "--subnet" in result.output


# ── router networks / import ────────────────────────────────────────────


def test_router_networks_table_and_json(monkeypatch):
    monkeypatch.setattr(router_cmd.router, "read_networks", lambda url: [
        router_mod.Network(kind="private", ssid="HomeNet", bands=("5GHz",),
                           security="WPA3-Personal", state="up",
                           subnet="192.0.2.0/24", passphrase="private-key"),
        router_mod.Network(kind="guest", ssid="GuestIoT", bands=("2.4GHz", "5GHz"),
                           security="WPA2-Personal", state="up",
                           subnet="198.51.100.0/24", passphrase="guest-key"),
    ])
    monkeypatch.setattr(router_cmd.router, "read_subnets",
                        lambda url: ["192.0.2.0/24", "198.51.100.0/24"])
    text = _invoke("router", "networks")
    assert text.exit_code == 0, text.output
    assert "GuestIoT" in text.output
    assert "guest" in text.output
    assert "private-key" not in text.output
    assert "guest-key" not in text.output
    payload = json.loads(_invoke("router", "networks", "--json").output)
    assert [net["ssid"] for net in payload["networks"]] == ["HomeNet", "GuestIoT"]
    assert payload["subnets"] == ["192.0.2.0/24", "198.51.100.0/24"]


def test_router_networks_with_no_networks_warns(monkeypatch):
    monkeypatch.setattr(router_cmd.router, "read_networks", lambda url: [])
    monkeypatch.setattr(router_cmd.router, "read_subnets", lambda url: [])
    result = _invoke("router", "networks")
    assert result.exit_code == 0
    assert "no Wi-Fi networks" in result.output


def test_router_networks_failure_is_exit_2(monkeypatch):
    def boom(url):
        raise router_mod.NotConfigured("no password", "router login")

    monkeypatch.setattr(router_cmd.router, "read_networks", boom)
    result = _invoke("router", "networks")
    assert result.exit_code == 2
    assert "router login" in result.output


def test_router_import_previews_and_then_writes(monkeypatch):
    monkeypatch.setattr(router_cmd.router, "read_leases", lambda url, pool: _snapshot())
    preview = _invoke("router", "import", "--json")
    assert preview.exit_code == 0, preview.output
    payload = json.loads(preview.output)
    assert payload["dry_run"] is True
    assert [device["id"] for device in payload["candidates"]] == [
        "android", "levoit-purifier"]
    assert inventory.load() == []
    write = _invoke("router", "import", "--write", "--json")
    assert write.exit_code == 0, write.output
    written = json.loads(write.output)
    assert [device["id"] for device in written["added"]] == ["android",
                                                             "levoit-purifier"]
    assert len(inventory.load()) == 2


def test_router_import_refuses_contradictory_flags():
    result = _invoke("router", "import", "--write", "--dry-run")
    assert result.exit_code == 2
    assert "contradict" in result.output


def test_router_import_reports_randomised_macs_in_the_preview(monkeypatch):
    snapshot = router_mod.RouterSnapshot(
        router="http://192.0.2.1/",
        leases=(router_mod.Lease(ip="192.0.2.11", mac="82:C4:78:B6:04:CD",
                                 hostname="iPhone", active=True, pool="default"),),
        hosts=(), pools=("default",))
    monkeypatch.setattr(router_cmd.router, "read_leases",
                        lambda url, pool: snapshot)
    result = _invoke("router", "import")
    assert result.exit_code == 0
    assert "randomised phone MAC" in result.output


# ── projector ───────────────────────────────────────────────────────────


def _projector_device() -> Device:
    device = Device(id="projector", name="Projector", kind="media",
                    provider="pjlink", address="192.0.2.70",
                    capabilities=["power"])
    inventory.add(device, replace=True)
    return device


def test_projector_command_dispatches(monkeypatch):
    _projector_device()
    monkeypatch.setattr(pjlink, "projector_action",
                        lambda device, action, value="": {
                            "provider": "pjlink",
                            "state": {"power": "on", "attributes": {"input": "31"}}})
    result = _invoke("projector", "projector", "status")
    assert result.exit_code == 0, result.output
    assert "on" in result.output
    payload = json.loads(_invoke("projector", "projector", "status", "--json").output)
    assert payload["result"]["state"]["power"] == "on"


def test_projector_action_validation_and_provider_gate():
    _projector_device()
    assert _invoke("projector", "projector", "teleport").exit_code == 2
    _add(provider="manual", kind="light", capabilities=["power"])
    result = _invoke("projector", "desk-lamp", "status")
    assert result.exit_code == 2
    assert "not PJLink" in result.output


def test_projector_status_failure_is_exit_1(monkeypatch):
    _projector_device()

    def boom(device, action, value=""):
        raise ProviderError("projector is cooling down", "wait")

    monkeypatch.setattr(pjlink, "projector_action", boom)
    result = _invoke("projector", "projector", "status")
    assert result.exit_code == 1
    assert "cooling down" in result.output


# ── somneo ──────────────────────────────────────────────────────────────


def _somneo_device() -> Device:
    device = Device(id="wake-light", name="Somneo", kind="light",
                    provider="somneo", address="192.0.2.60",
                    capabilities=["power", "brightness"])
    inventory.add(device, replace=True)
    return device


def test_somneo_command_status_and_probe(monkeypatch):
    _somneo_device()
    monkeypatch.setattr(somneo, "state", lambda device: {
        "power": "on", "attributes": {"brightness_pct": 80, "model": "HF3670/12"}})
    monkeypatch.setattr(somneo, "probe", lambda device: {
        "supported": True, "verified": True, "host": "192.0.2.60",
        "model": "HF3670/12", "hint": ""})
    status = _invoke("somneo", "wake-light", "status")
    assert status.exit_code == 0, status.output
    assert "on" in status.output
    probe = _invoke("somneo", "wake-light", "probe")
    assert probe.exit_code == 0
    assert "local JSON API" in probe.output
    assert "HF3670/12" in probe.output


def test_somneo_command_probe_reports_an_unsupported_model(monkeypatch):
    _somneo_device()
    monkeypatch.setattr(somneo, "probe", lambda device: {
        "supported": False, "host": "192.0.2.60", "reason": "timed out",
        "fallback": "smart plug / IR blaster / Somneo app automation"})
    result = _invoke("somneo", "wake-light", "probe")
    assert result.exit_code == 0
    assert "does not expose" in result.output
    assert "smart plug" in result.output


def test_somneo_command_alarm_requires_time(monkeypatch):
    _somneo_device()
    result = _invoke("somneo", "wake-light", "alarm")
    assert result.exit_code == 2
    assert "--time" in result.output


def test_somneo_command_dispatches_alarm_and_brightness(monkeypatch):
    _somneo_device()
    monkeypatch.setattr(somneo, "alarm", lambda device, **kwargs: {
        "provider": "somneo", "slot": "alarm0", "time": "07:00",
        "days": ["mon"], "curve": "sunny day", "level": 20, "minutes": 30,
        "sound": "off"})
    monkeypatch.setattr(somneo, "apply", lambda device, command: {
        "provider": "somneo", "sent": command})
    alarm = _invoke("somneo", "wake-light", "alarm", "--time", "07:00")
    assert alarm.exit_code == 0, alarm.output
    assert "07:00" in alarm.output
    brightness = _invoke("somneo", "wake-light", "brightness", "40")
    assert brightness.exit_code == 0, brightness.output


# ── wake ────────────────────────────────────────────────────────────────


WAKE_YAML = """
version: 1
name: Morning
times: ["07:00"]
weekdays: [mon, tue]
ramp_minutes: 2
brightness: 80
phrase: "Good morning"
devices: [desk-lamp]
""".strip()


def _write_wake(text: str = WAKE_YAML) -> None:
    paths.ensure_dir()
    paths.wake_path().write_text(text, encoding="utf-8")


def test_wake_plan_json_has_the_timeline():
    _add()
    _write_wake()
    result = _invoke("wake", "plan", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["name"] == "Morning"
    assert [step["action"] for step in payload["steps"]][-1] == "speak"
    assert payload["steps"][0]["offset"] == -120


def test_wake_runs_dry_and_reports_steps():
    _add()
    _write_wake()
    result = _invoke("wake", "run", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["dry_run"] is True
    assert all(step["ok"] for step in payload["steps"])
    assert "would" in payload["steps"][0]["detail"]


def test_wake_schedule_prints_the_exact_commands():
    _write_wake()
    result = _invoke("wake", "schedule", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["cron"] == "0 7 * * 1,2"
    assert "schtasks" in payload
    assert "navig cron add" in payload["navig_cron"]
    text = _invoke("wake", "schedule")
    assert text.exit_code == 0
    assert "schtasks" in text.output


def test_wake_plan_without_config_is_exit_2():
    result = _invoke("wake", "plan")
    assert result.exit_code == 2
    # The hint prints the full path, which can be longer than any terminal line —
    # Rich then folds it mid-word, so compare the text with the line breaks removed.
    assert "wake.yaml" in result.output.replace("\n", "")


def test_wake_test_success_and_failure(monkeypatch):
    _add()
    _write_wake()
    monkeypatch.setattr(wake_mod, "test", lambda config, devices: wake_mod.WakeResult(
        name=config.name, dry_run=False, steps=[
            wake_mod.StepOutcome(0, "ramp", "desk-lamp", True, detail="brightness 100%"),
            wake_mod.StepOutcome(1, "speak", "all rooms", True, detail="said"),
        ]))
    ok = _invoke("wake", "test")
    assert ok.exit_code == 0, ok.output
    assert "woke up" in ok.output
    monkeypatch.setattr(wake_mod, "test", lambda config, devices: wake_mod.WakeResult(
        name=config.name, dry_run=False, steps=[
            wake_mod.StepOutcome(0, "ramp", "desk-lamp", False,
                                 error="lamp refused", hint="check the lamp"),
        ]))
    failed = _invoke("wake", "test")
    assert failed.exit_code == 1
    assert "check the lamp" in failed.output


def test_providers_prints_the_govee_matter_guidance():
    result = _invoke("providers")
    assert result.exit_code == 0
    assert "Matter" in result.output
    assert "--provider ha" in result.output
