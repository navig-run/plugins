"""The CLI surface — add/list/status/control/scene/speak/watch/import, via CliRunner."""

from __future__ import annotations

import json

import typer
from typer.testing import CliRunner

from navig_home import discovery, inventory, paths
from navig_home.commands.home import app
from navig_home.inventory import Device

runner = CliRunner()


def _invoke(*args: str):
    return runner.invoke(app, list(args))


def _add_direct(**overrides) -> Device:
    data = {
        "id": "desk-lamp",
        "name": "Desk lamp",
        "room": "office",
        "kind": "light",
        "provider": "manual",
        "capabilities": ["power", "toggle", "brightness"],
    }
    data.update(overrides)
    device = Device(**data)
    inventory.add(device, replace=True)
    return device


def test_the_app_registers_as_a_typer_group():
    assert isinstance(app, typer.Typer)
    result = _invoke("--help")
    assert result.exit_code == 0
    for verb in ("scan", "add", "status", "speak", "watch", "providers", "scene"):
        assert verb in result.output


def test_add_writes_a_validated_device_and_reports_json():
    result = _invoke("add", "Desk lamp", "--provider", "govee",
                     "--address", "192.0.2.10", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["device"]["id"] == "desk-lamp"
    assert payload["device"]["kind"] == "light"  # inferred from the govee provider
    assert inventory.load()[0].address == "192.0.2.10"


def test_add_refuses_an_unknown_provider_with_exit_2():
    result = _invoke("add", "Lamp", "--provider", "zigbee")
    assert result.exit_code == 2
    assert "provider" in result.output


def test_add_refuses_an_ha_device_without_an_entity():
    result = _invoke("add", "Lamp", "--provider", "ha")
    assert result.exit_code == 2
    assert "entity_id" in result.output


def test_list_reports_the_inventory_as_a_table_and_as_json():
    _add_direct()
    text = _invoke("list")
    assert text.exit_code == 0
    assert "Desk lamp" in text.output
    assert "office" in text.output
    payload = json.loads(_invoke("list", "--json").output)
    assert payload["count"] == 1
    assert payload["devices"][0]["id"] == "desk-lamp"


def test_list_filters_by_room_and_kind():
    _add_direct()
    _add_direct(id="floor-lamp", name="Floor lamp", room="living room")
    assert json.loads(_invoke("list", "--room", "office", "--json").output)["count"] == 1
    assert json.loads(_invoke("list", "--kind", "switch", "--json").output)["count"] == 0


def test_an_empty_inventory_is_a_warning_not_a_failure():
    result = _invoke("list")
    assert result.exit_code == 0
    assert "no devices" in result.output
    status = _invoke("status", "--json")
    assert status.exit_code == 0
    payload = json.loads(status.output)
    assert payload["count"] == 0
    assert {row["provider"] for row in payload["providers"]} >= {"ha", "govee"}


def test_status_unknown_device_is_exit_2():
    _add_direct()
    result = _invoke("status", "attic")
    assert result.exit_code == 2
    assert "no device matches" in result.output


def test_status_for_one_device_renders_its_fields():
    _add_direct()
    result = _invoke("status", "desk", "--json")
    payload = json.loads(result.output)
    assert payload["device"]["device"] == "desk-lamp"
    assert payload["device"]["ready"] is True
    assert _invoke("status", "desk").exit_code == 0


def test_on_an_unconfigured_provider_explains_the_setup_and_exits_2():
    _add_direct(provider="ha", entity_id="light.desk", address="")
    result = _invoke("on", "desk-lamp")
    assert result.exit_code == 2
    assert "HA_URL" in result.output


def test_on_a_manual_device_is_an_operation_failure_and_exits_1():
    _add_direct()
    result = _invoke("on", "desk-lamp")
    assert result.exit_code == 1
    assert "inventory-only" in result.output


def test_set_refuses_a_pair_without_an_equals_sign():
    _add_direct()
    result = _invoke("set", "desk-lamp", "brightness")
    assert result.exit_code == 2
    assert "key=value" in result.output


def test_set_checks_the_capability_before_any_io():
    _add_direct(capabilities=["power"])
    result = _invoke("set", "desk-lamp", "brightness=40")
    assert result.exit_code == 2
    assert "--capability brightness" in result.output


def test_vacuum_rejects_an_unknown_action():
    _add_direct(id="vac", name="Vac", kind="vacuum", capabilities=["power", "vacuum"])
    result = _invoke("vacuum", "vac", "explode")
    assert result.exit_code == 2
    assert "start" in result.output


def test_climate_on_a_manual_device_says_what_is_missing():
    _add_direct(id="ac", name="AC", kind="climate",
                capabilities=["power", "target_temp", "mode"])
    result = _invoke("climate", "ac", "temp", "22")
    assert result.exit_code == 1
    assert "inventory-only" in result.output


def test_providers_prints_readiness_and_speech_channels_as_json():
    result = _invoke("providers", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.output)
    names = {row["provider"] for row in payload["providers"]}
    assert names == {"ha", "govee", "tuya", "miio", "broadlink", "dreo", "vesync",
                     "somneo", "pjlink", "lefant", "lg", "alexa", "tv", "manual"}
    assert {row["channel"] for row in payload["speech"]} == {
        "alexa", "ha-tts", "ha-notify", "telegram"}
    assert payload["paths"]["devices"].endswith("devices.yaml")


def test_providers_text_output_is_a_table_with_next_steps():
    result = _invoke("providers")
    assert result.exit_code == 0
    assert "Next step" in result.output
    assert "needs setup" in result.output


def test_providers_keeps_the_install_extra_brackets_readable(monkeypatch):
    from navig_home.providers import base

    monkeypatch.setattr(base, "installed", lambda module: False)
    result = _invoke("providers")
    assert result.exit_code == 0
    assert "navig-home[tuya]" in result.output


def test_scene_list_with_no_file_is_a_warning():
    result = _invoke("scene", "list")
    assert result.exit_code == 0
    assert "no scenes" in result.output


def _write_scenes(text: str) -> None:
    paths.ensure_dir()
    paths.scenes_path().write_text(text, encoding="utf-8")


def test_scene_run_dry_run_previews_and_exits_0():
    _add_direct()
    _write_scenes("version: 1\nscenes:\n  - name: movie\n"
                  "    steps:\n      - device: desk-lamp\n        power: on\n")
    result = _invoke("scene", "run", "movie", "--dry-run")
    assert result.exit_code == 0
    assert "dry run" in result.output
    assert "would power on" in result.output


def test_scene_run_reports_a_failed_step_and_exits_1():
    _write_scenes("version: 1\nscenes:\n  - name: movie\n"
                  "    steps:\n      - device: ghost\n        power: on\n")
    result = _invoke("scene", "run", "movie")
    assert result.exit_code == 1
    assert "1 step(s) failed" in result.output


def test_import_from_a_file_merges_devices():
    source = paths.home_dir() / "incoming.yaml"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(
        "version: 1\ndevices:\n"
        "  - {id: imported-lamp, name: Imported lamp, kind: light, provider: manual}\n",
        encoding="utf-8")
    result = _invoke("import", "--from", "file", "--file", str(source), "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [device["id"] for device in payload["added"]] == ["imported-lamp"]
    assert len(inventory.load()) == 1


def test_import_dry_run_does_not_write():
    source = paths.home_dir() / "incoming.yaml"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(
        "version: 1\ndevices:\n"
        "  - {id: preview, name: Preview, kind: switch, provider: manual}\n",
        encoding="utf-8")
    result = _invoke("import", "--from", "file", "--file", str(source), "--dry-run", "--json")
    assert result.exit_code == 0
    assert inventory.load() == []


def test_remove_needs_the_id_and_yes_writes_the_change():
    _add_direct()
    missing = _invoke("remove", "ghost", "--yes")
    assert missing.exit_code == 2
    result = _invoke("remove", "desk-lamp", "--yes")
    assert result.exit_code == 0
    assert inventory.load() == []


def test_speak_without_any_channel_exits_2_with_both_setups():
    result = _invoke("speak", "Hello")
    assert result.exit_code == 2
    assert "TTS" in result.output
    assert "TELEGRAM" in result.output


def test_speak_dry_run_shows_the_routing(monkeypatch):
    monkeypatch.setenv("NAVIG_HA_TTS_ENTITY", "tts.engine")
    _add_direct(id="kitchen", name="Kitchen", kind="media", provider="ha",
                entity_id="media_player.kitchen", capabilities=["power"])
    result = _invoke("speak", "Dinner", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["dry_run"] is True
    assert payload["would"][0]["target"] == "media_player.kitchen"


def test_watch_once_json_reports_a_baseline():
    _add_direct()
    result = _invoke("watch", "--once", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["once"] is True
    assert payload["devices"][0]["device"] == "desk-lamp"


def test_watch_announce_without_a_channel_fails_fast():
    _add_direct()
    result = _invoke("watch", "--announce", "--once")
    assert result.exit_code == 2
    assert "speech channel" in result.output


def test_watch_with_nothing_to_watch_is_a_warning():
    _add_direct(kind="sensor", capabilities=["sensor"])
    result = _invoke("watch", "--once")
    assert result.exit_code == 0
    assert "nothing to watch" in result.output


def test_scan_renders_a_host_table(monkeypatch):
    host = discovery.Host(ip="192.0.2.12", mac="40:A9:CF:E8:34:D4",
                          vendor="Amazon Technologies", online=True,
                          kind="media", protocol="", evidence=["SSDP: Fire TV"])
    host.services.append(discovery.Service(name="adb", port=5555, protocol="tcp"))
    monkeypatch.setattr(discovery, "scan", lambda *a, **k: [host])
    result = _invoke("scan", "--subnet", "192.0.2.0/24")
    assert result.exit_code == 0, result.output
    assert "192.0.2.12" in result.output
    assert "adb:5555" in result.output
    payload = json.loads(_invoke("scan", "--json").output)
    assert payload["hosts"][0]["ip"] == "192.0.2.12"
    assert payload["iot_candidates"] == 0


def test_scan_with_no_iot_candidate_teaches_the_switches(monkeypatch):
    host = discovery.Host(ip="192.0.2.1", online=True, vendor="Sagemcom",
                          evidence=["this machine"])
    monkeypatch.setattr(discovery, "scan", lambda *a, **k: [host])
    result = _invoke("scan")
    assert result.exit_code == 0
    assert "no smart-home endpoint" in result.output
    assert "LAN Control" in result.output
