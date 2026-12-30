"""Dispatch to navig: fixed argv lists, fallbacks, honest failures (no subprocesses)."""

from __future__ import annotations

import json

from navig_alice.backend import (
    Backend,
    CommandResult,
    Outcome,
    devices_from_payload,
    failure_reason,
    json_payload,
)
from navig_alice.config import Settings


def ok(stdout: str = "{}") -> CommandResult:
    return CommandResult(ok=True, stdout=stdout)


def failed(stderr: str = "boom", returncode: int = 2) -> CommandResult:
    return CommandResult(ok=False, stderr=stderr, returncode=returncode)


class Runner:
    def __init__(self, responses: dict[tuple[str, ...], CommandResult] | None = None,
                 default: CommandResult | None = None) -> None:
        self.responses = dict(responses or {})
        self.default = default or ok()
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout: float) -> CommandResult:
        self.calls.append(list(argv))
        for key, result in self.responses.items():
            if tuple(argv[1:1 + len(key)]) == key:
                return result
        return self.default


def make_backend(
    runner: Runner,
    *,
    present: bool = True,
    available: set[str] | None = None,
    **settings_kwargs,
) -> Backend:
    probe = (lambda verb: verb in available) if available is not None else None
    backend = Backend(
        settings=Settings(**settings_kwargs),
        runner=runner,
        availability=probe,
    )
    backend._navig_present = present
    return backend


def tail(calls: list[list[str]]) -> list[list[str]]:
    return [call[1:] for call in calls]


# ── device on / off / toggle ────────────────────────────────────────────────


def test_home_is_the_first_backend_and_the_argv_is_a_list():
    runner = Runner()
    backend = make_backend(runner, available={"home"})
    outcome = backend.device("on", "лампу")
    assert outcome.ok and outcome.code == "device_on"
    assert tail(runner.calls) == [["home", "on", "ламп", "--json"]]


def test_the_device_phrase_is_one_argument_never_a_shell_string():
    runner = Runner()
    backend = make_backend(runner, available={"home"})
    backend.device("on", "lamp; rm -rf /")
    argv = tail(runner.calls)[0]
    assert argv[0] == "home"
    assert argv[1] == "on"
    assert len(argv) == 4  # home on <one device> --json
    assert argv[2] == "lamp rm -rf /"


def test_a_home_failure_falls_back_to_lights():
    runner = Runner({
        ("home", "on", "lamp", "--json"): failed("no device matches"),
        ("lights", "on", "lamp", "--json"): ok('{"ok": true}'),
    })
    backend = make_backend(runner, available={"home", "lights"})
    outcome = backend.device("on", "lamp")
    assert outcome.ok and outcome.code == "device_on"
    assert tail(runner.calls) == [
        ["home", "on", "lamp", "--json"],
        ["lights", "on", "lamp", "--json"],
    ]


def test_a_generic_light_phrase_uses_lights_all():
    runner = Runner({
        ("home", "off", "свет", "--json"): failed("no device matches"),
        ("lights", "off", "--all", "--json"): ok('{"ok": true}'),
    })
    backend = make_backend(runner, available={"home", "lights"})
    outcome = backend.device("off", "свет")
    assert outcome.ok
    assert ["lights", "off", "--all", "--json"] in tail(runner.calls)


def test_a_named_light_that_home_cannot_find_uses_the_lights_target():
    runner = Runner({
        ("home", "on", "ламп", "--json"): failed("no device matches лампу"),
        ("lights", "on", "ламп", "--json"): ok(),
    })
    backend = make_backend(runner, available={"home", "lights"})
    assert backend.device("on", "лампу").ok
    assert tail(runner.calls)[-1] == ["lights", "on", "ламп", "--json"]


def test_a_tv_target_goes_to_navig_tv():
    runner = Runner({
        ("tv", "status", "--json"): ok('{"tv": {"awake": false, "model": "Fire TV"}}'),
        ("tv", "power", "--on", "--json"): ok(),
    })
    backend = make_backend(runner, available={"tv"})
    outcome = backend.device("on", "телевизор")
    assert outcome.ok and outcome.code == "tv_on"
    assert ["tv", "power", "--on", "--json"] in tail(runner.calls)


def test_the_tv_already_on_is_reported_without_a_power_call():
    runner = Runner({("tv", "status", "--json"): ok('{"tv": {"awake": true}}')})
    backend = make_backend(runner, available={"tv"})
    outcome = backend.device("on", "tv")
    assert outcome.ok and outcome.code == "already_on"
    assert all(call[0] != "power" for call in tail(runner.calls))


def test_the_tv_already_off_is_reported():
    runner = Runner({("tv", "status", "--json"): ok('{"tv": {"awake": false}}')})
    backend = make_backend(runner, available={"tv"})
    outcome = backend.device("off", "tv")
    assert outcome.ok and outcome.code == "already_off"


def test_a_named_device_failure_keeps_the_honest_reason():
    runner = Runner({("home", "on", "lamp", "--json"): failed("lamp is offline")})
    backend = make_backend(runner, available={"home"})
    outcome = backend.device("on", "lamp")
    assert outcome.ok is False
    assert outcome.code == "device_failed"
    assert outcome.params["reason"] == "error"
    assert outcome.params["command"].startswith("navig home on")
    assert "lamp is offline" in outcome.params["detail"]


def test_no_backend_at_all_is_named_in_the_outcome():
    runner = Runner()
    backend = make_backend(runner, available=set())
    outcome = backend.device("on", "lamp")
    assert outcome.ok is False
    assert outcome.code == "no_home"
    assert "navig home" in outcome.params["command"]


def test_a_missing_navig_binary_is_reported_as_such():
    runner = Runner()
    backend = make_backend(runner, present=False)
    outcome = backend.device("on", "lamp")
    assert outcome.code == "no_navig"
    assert runner.calls == []


# ── set value ───────────────────────────────────────────────────────────────


def test_set_value_uses_home_set_with_one_assignment_argument():
    runner = Runner()
    backend = make_backend(runner, available={"home"})
    outcome = backend.set_value("лампу", "brightness=40")
    assert outcome.ok and outcome.code == "value_set"
    assert outcome.params["kind"] == "brightness"
    assert outcome.params["number"] == "40"
    assert tail(runner.calls) == [["home", "set", "ламп", "brightness=40", "--json"]]


def test_set_value_falls_back_to_the_lights_command():
    runner = Runner({
        ("home", "set", "lamp", "temp=4000", "--json"): failed("no such device"),
        ("lights", "temp", "4000", "lamp", "--json"): ok(),
    })
    backend = make_backend(runner, available={"home", "lights"})
    outcome = backend.set_value("lamp", "temp=4000")
    assert outcome.ok and outcome.params["kind"] == "temperature"
    assert tail(runner.calls)[-1] == ["lights", "temp", "4000", "lamp", "--json"]


def test_set_value_without_any_backend_is_named():
    backend = make_backend(Runner(), available=set())
    outcome = backend.set_value("lamp", "brightness=10")
    assert outcome.code == "no_home"
    assert "navig home set" in outcome.params["command"]


# ── vacuum ──────────────────────────────────────────────────────────────────


def test_vacuum_finds_the_device_in_the_inventory():
    runner = Runner({
        ("home", "list", "--json"): ok(json.dumps({"devices": [
            {"id": "roborock", "name": "Roborock", "kind": "vacuum"},
            {"id": "lamp", "name": "Lamp", "kind": "light"},
        ]})),
        ("home", "vacuum", "roborock", "start", "--json"): ok(),
    })
    backend = make_backend(runner, available={"home"})
    outcome = backend.vacuum("start")
    assert outcome.ok and outcome.code == "vacuum"
    assert ["home", "vacuum", "roborock", "start", "--json"] in tail(runner.calls)


def test_vacuum_without_an_inventory_entry_is_honest():
    runner = Runner({("home", "list", "--json"): ok('{"devices": []}')})
    backend = make_backend(runner, available={"home"})
    outcome = backend.vacuum("start")
    assert outcome.code == "vacuum_missing"


def test_vacuum_without_navig_home_is_honest():
    backend = make_backend(Runner(), available=set())
    assert backend.vacuum("start").code == "no_home"


def test_vacuum_accepts_an_explicit_device():
    runner = Runner({("home", "vacuum", "robe", "dock", "--json"): ok()})
    backend = make_backend(runner, available={"home"})
    assert backend.vacuum("dock", "robe").ok
    assert ["home", "vacuum", "robe", "dock", "--json"] in tail(runner.calls)


# ── status / brief / asks ───────────────────────────────────────────────────


def test_status_summarises_the_home_json():
    payload = {"ok": True, "devices": [
        {"id": "lamp", "kind": "light", "ok": True},
        {"id": "vac", "kind": "vacuum", "state": {"online": False, "status": "cleaning"}},
    ]}
    runner = Runner({("home", "status", "--json"): ok(json.dumps(payload))})
    backend = make_backend(runner, available={"home"})
    outcome = backend.status()
    assert outcome.ok and outcome.code == "status_home"
    assert outcome.params == {"devices": 2, "responding": 1, "vacuum": "cleaning"}


def test_status_with_an_empty_inventory_is_actionable():
    runner = Runner({("home", "status", "--json"): ok('{"ok": true, "count": 0, "devices": []}')})
    backend = make_backend(runner, available={"home"})
    outcome = backend.status()
    assert outcome.ok is False
    assert outcome.code == "devices_empty"


def test_status_falls_back_to_lights_providers():
    payload = {"providers": {"lan": True, "cloud": False}}
    runner = Runner({("lights", "status", "--json"): ok(json.dumps(payload))})
    backend = make_backend(runner, available={"lights"})
    outcome = backend.status()
    assert outcome.ok and outcome.code == "lights"
    assert outcome.params == {"ready": ["lan"], "missing": ["cloud"]}


def test_status_falls_back_to_the_tv():
    payload = {"tv": {"awake": True, "model": "AFTR", "current_app": "YouTube"}}
    runner = Runner({("tv", "status", "--json"): ok(json.dumps(payload))})
    backend = make_backend(runner, available={"tv"})
    outcome = backend.status()
    assert outcome.ok and outcome.code == "tv"
    assert outcome.params["on"] is True and outcome.params["app"] == "YouTube"


def test_status_with_nothing_configured_is_honest():
    backend = make_backend(Runner(), available=set())
    outcome = backend.status()
    assert outcome.ok is False and outcome.code == "status_none"


def test_brief_reads_the_command_when_it_exists():
    runner = Runner({("brief",): ok("all quiet on the western front")})
    backend = make_backend(runner, available={"brief"})
    outcome = backend.brief()
    assert outcome.ok and outcome.code == "brief"
    assert "all quiet" in outcome.params["text"]


def test_brief_missing_is_reported():
    backend = make_backend(Runner(), available=set())
    assert backend.brief().code == "brief_missing"


def test_ask_devices_lists_names_and_the_remainder():
    payload = {"devices": [{"name": f"D{index}"} for index in range(10)]}
    runner = Runner({("home", "list", "--json"): ok(json.dumps(payload))})
    backend = make_backend(runner, available={"home"})
    outcome = backend.ask("devices")
    assert outcome.ok and outcome.code == "devices"
    assert outcome.params["count"] == 10
    assert outcome.params["more"] == 2
    assert len(outcome.params["names"]) == 8


def test_ask_devices_with_an_empty_inventory_says_so():
    runner = Runner({("home", "list", "--json"): ok('{"devices": []}')})
    backend = make_backend(runner, available={"home"})
    assert backend.ask("devices").code == "devices_empty"


def test_ask_scan_reports_hosts_and_candidates():
    payload = {"hosts": [{"ip": "1"}, {"ip": "2"}], "iot_candidates": 1}
    runner = Runner({("home", "scan", "--json"): ok(json.dumps(payload))})
    backend = make_backend(runner, available={"home"})
    outcome = backend.ask("scan")
    assert outcome.ok
    assert outcome.params == {"hosts": 2, "candidates": 1}


def test_ask_providers_reports_readiness():
    payload = {"providers": [{"provider": "ha", "ready": True},
                             {"provider": "govee", "ready": False}]}
    runner = Runner({("home", "providers", "--json"): ok(json.dumps(payload))})
    backend = make_backend(runner, available={"home"})
    outcome = backend.ask("providers")
    assert outcome.ok
    assert outcome.params == {"ready": ["ha"], "missing": ["govee"]}


def test_ask_refuses_an_unknown_action():
    outcome = Backend(settings=Settings()).ask("delete_files")
    assert outcome.ok is False and outcome.code == "ask_refused"


def test_ask_lights_without_the_command_is_named():
    backend = make_backend(Runner(), available=set())
    outcome = backend.ask("lights")
    assert outcome.code == "no_lights"
    assert "navig lights" in outcome.params["command"]


# ── plumbing ────────────────────────────────────────────────────────────────


def test_availability_is_cached():
    runner = Runner()
    backend = make_backend(runner, available=None)
    backend._navig_present = True
    assert backend.available("home") is True
    calls = len(runner.calls)
    assert backend.available("home") is True
    assert len(runner.calls) == calls


def test_json_payload_tolerates_a_banner_line():
    result = CommandResult(ok=True, stdout="banner\n{\"ok\": true}\n")
    assert json_payload(result) == {"ok": True}


def test_json_payload_returns_none_for_garbage():
    assert json_payload(CommandResult(ok=True, stdout="not json")) is None
    assert json_payload(CommandResult(ok=True, stdout="")) is None


def test_failure_reason_maps_missing_and_timeout():
    assert failure_reason(CommandResult(ok=False, missing=True))[0] == "missing"
    assert failure_reason(CommandResult(ok=False, timed_out=True))[0] == "timeout"


def test_failure_reason_reads_a_json_error():
    result = CommandResult(ok=False, stdout='{"error": "no device", "hint": "navig home list"}')
    reason, detail = failure_reason(result)
    assert reason == "error"
    assert "no device" in detail and "navig home list" in detail


def test_failure_reason_recognises_an_empty_inventory():
    result = CommandResult(ok=False, stdout="✗ the inventory is empty\nadd a device")
    assert failure_reason(result)[0] == "no_inventory"


def test_failure_reason_strips_decorations_from_stderr():
    result = CommandResult(ok=False, stderr="✗ boom\n⚠ careful")
    reason, detail = failure_reason(result)
    assert reason == "error"
    assert "✗" not in detail


def test_devices_from_payload_accepts_both_shapes():
    assert devices_from_payload([{"id": "a"}]) == [{"id": "a"}]
    assert devices_from_payload({"devices": [{"id": "a"}]}) == [{"id": "a"}]
    assert devices_from_payload({"items": [{"id": "a"}]}) == [{"id": "a"}]
    assert devices_from_payload("nope") == []


def test_an_outcome_carries_structured_params():
    outcome = Outcome(False, "device_failed", {"action": "on", "device": "lamp"}, detail="d")
    assert outcome.code == "device_failed"
    assert outcome.params["device"] == "lamp"
