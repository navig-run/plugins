"""The inventory: schema, validation, targeting, adapters, and atomic persistence."""

from __future__ import annotations

import pytest

from navig_home import inventory, paths
from navig_home.errors import InventoryError, NotFound


def _light(**overrides) -> inventory.Device:
    data = {
        "id": "desk-lamp",
        "name": "Desk lamp",
        "room": "office",
        "kind": "light",
        "provider": "govee",
        "address": "192.0.2.10",
        "model": "H6159",
    }
    data.update(overrides)
    return inventory.Device(**data)


def test_the_state_directory_follows_navig_config_dir(isolated_home):
    assert paths.home_dir() == isolated_home / "home"
    assert paths.devices_path() == isolated_home / "home" / "devices.yaml"
    assert paths.scenes_path().name == "scenes.yaml"
    assert paths.persona_path().name == "persona.yaml"


def test_a_missing_inventory_is_empty_not_an_error():
    assert inventory.load() == []


def test_a_device_roundtrips_through_yaml_without_losing_fields():
    device = _light(notes="north wall", capabilities=["power", "brightness", "color"])
    inventory.add(device)
    loaded = inventory.load()
    assert len(loaded) == 1
    assert loaded[0] == device
    text = paths.devices_path().read_text(encoding="utf-8")
    assert "version: 1" in text
    assert "desk-lamp" in text


def test_a_save_leaves_no_temporary_file_behind():
    inventory.add(_light())
    leftovers = list(paths.devices_path().parent.glob("*.tmp"))
    assert leftovers == []


def test_add_infers_capabilities_from_the_kind():
    device = _light(capabilities=[])
    inventory.add(device)
    assert inventory.load()[0].capabilities == inventory.KIND_CAPABILITIES["light"]


def test_a_duplicate_id_is_refused_with_recovery_hint():
    inventory.add(_light())
    with pytest.raises(InventoryError) as excinfo:
        inventory.add(_light(name="Second lamp"))
    assert "already exists" in str(excinfo.value)
    assert "--replace" in excinfo.value.hint


def test_replace_overwrites_the_same_id():
    inventory.add(_light())
    inventory.add(_light(name="Renamed lamp"), replace=True)
    devices = inventory.load()
    assert len(devices) == 1
    assert devices[0].name == "Renamed lamp"


def test_an_unknown_provider_lists_the_choices():
    with pytest.raises(InventoryError) as excinfo:
        inventory.add(_light(provider="zigbee"))
    assert "provider" in str(excinfo.value)


def test_a_home_assistant_device_needs_an_entity_id():
    with pytest.raises(InventoryError) as excinfo:
        inventory.add(_light(provider="ha", address=""))
    assert "entity_id" in str(excinfo.value)


def test_a_secret_in_token_env_is_refused():
    with pytest.raises(InventoryError) as excinfo:
        inventory.add(_light(provider="miio", kind="vacuum", entity_id="",
                             address="192.0.2.20", token_env="sk-live-abc123"))
    assert "environment-variable name" in str(excinfo.value)


def test_a_tuya_device_needs_its_datapoint_mapping_to_be_valid():
    with pytest.raises(InventoryError) as excinfo:
        inventory.add(inventory.Device(id="plug", name="Plug", kind="switch",
                                       provider="tuya", dev_id="abc", address="192.0.2.30",
                                       token_env="PLUG_KEY", dps={"power": "not-a-dp"}))
    assert "datapoint number" in str(excinfo.value)


def test_ir_codes_must_be_even_length_hex():
    with pytest.raises(InventoryError) as excinfo:
        inventory.add(inventory.Device(id="ac", name="AC", kind="climate",
                                       provider="broadlink", address="192.0.2.40",
                                       mac="aa:bb:cc:dd:ee:ff", devtype="0x2712",
                                       ir={"on": "zz"}))
    assert "hex" in str(excinfo.value)


def test_an_unknown_yaml_field_is_reported_not_ignored():
    paths.ensure_dir()
    paths.devices_path().write_text(
        "version: 1\ndevices:\n  - id: x\n    name: X\n    provider: manual\n    colour: blue\n",
        encoding="utf-8")
    with pytest.raises(InventoryError) as excinfo:
        inventory.load()
    assert "unknown field" in str(excinfo.value)


def test_malformed_yaml_names_the_file():
    paths.ensure_dir()
    paths.devices_path().write_text("devices: [unclosed\n", encoding="utf-8")
    with pytest.raises(InventoryError) as excinfo:
        inventory.load()
    assert "not valid YAML" in str(excinfo.value)
    assert "devices.yaml" in str(excinfo.value)


def test_duplicate_ids_in_the_file_are_reported():
    paths.ensure_dir()
    paths.devices_path().write_text(
        "version: 1\ndevices:\n"
        "  - {id: a, name: A, provider: manual}\n"
        "  - {id: a, name: B, provider: manual}\n",
        encoding="utf-8")
    with pytest.raises(InventoryError) as excinfo:
        inventory.load()
    assert "duplicate id" in str(excinfo.value)


def test_resolve_matches_id_name_and_unique_fragment():
    devices = [_light(), _light(id="floor-lamp", name="Floor lamp")]
    assert inventory.resolve("desk-lamp", devices).name == "Desk lamp"
    assert inventory.resolve("desk lamp", devices).id == "desk-lamp"
    assert inventory.resolve("floor", devices).id == "floor-lamp"


def test_an_ambiguous_target_lists_ids_not_just_names():
    devices = [_light(), _light(id="desk-right", name="Desk right")]
    with pytest.raises(NotFound) as excinfo:
        inventory.resolve("desk", devices)
    assert "desk-lamp" in str(excinfo.value)
    assert "desk-right" in str(excinfo.value)


def test_an_unknown_target_points_at_list():
    with pytest.raises(NotFound) as excinfo:
        inventory.resolve("attic", [_light()])
    assert "navig home list" in excinfo.value.hint


def test_ha_states_become_devices_for_controllable_domains():
    states = [
        {"entity_id": "light.desk_lamp", "attributes": {"friendly_name": "Desk lamp"}},
        {"entity_id": "switch.fan", "attributes": {}},
        {"entity_id": "sensor.temperature", "attributes": {}},
        {"entity_id": "vacuum.roborock", "attributes": {"friendly_name": "Roborock"}},
    ]
    devices = inventory.from_ha_states(states, room="office")
    assert [device.kind for device in devices] == ["light", "switch", "vacuum"]
    assert devices[0].id == "desk-lamp"
    assert devices[0].room == "office"
    assert all(device.provider == "ha" for device in devices)
    assert devices[0].entity_id == "light.desk_lamp"


def test_ha_import_deduplicates_entity_ids_that_slug_the_same():
    states = [{"entity_id": "light.desk_lamp", "attributes": {}},
              {"entity_id": "switch.desk_lamp", "attributes": {}}]
    devices = inventory.from_ha_states(states)
    assert [device.id for device in devices] == ["desk-lamp", "desk-lamp-2"]


def test_govee_adapters_build_light_entries():
    lan = inventory.from_govee_lan(
        [{"ip": "192.0.2.10", "sku": "H6159", "device": "AB:CD", "name": "Desk"}])
    cloud = inventory.from_govee_cloud(
        [{"device": "AB:CD", "model": "H6159", "name": "Floor lamp"}])
    assert lan[0].address == "192.0.2.10"
    assert lan[0].provider == "govee"
    assert cloud[0].dev_id == "AB:CD"
    assert cloud[0].model == "H6159"


def test_scan_hosts_become_reviewable_candidates():
    class Host:
        ip = "192.0.2.50"
        protocol = "ha"
        kind = "other"

    devices = inventory.from_scan_hosts([Host()])
    assert devices[0].provider == "ha"
    assert "discovered" in devices[0].notes


def test_merge_skips_existing_and_reports_it():
    existing = [_light()]
    merged, result = inventory.merge(existing, [_light(name="Changed")])
    assert len(merged) == 1
    assert merged[0].name == "Desk lamp"
    assert [device.id for device in result.skipped] == ["desk-lamp"]


def test_merge_replaces_when_asked():
    existing = [_light()]
    merged, result = inventory.merge(existing, [_light(name="Changed")], replace=True)
    assert merged[0].name == "Changed"
    assert len(result.updated) == 1


def test_slugify_makes_a_typed_id():
    assert inventory.slugify("Living Room — Desk Lamp!") == "living-room-desk-lamp"
    assert inventory.slugify("") == "device"
