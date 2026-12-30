"""The LG provider: OAuth session store, normalization, status, and ThinQ control.

Everything here is a fake — no LG cloud, no aiohttp, no browser.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from navig_home import paths
from navig_home.errors import NotConfigured, UsageError
from navig_home.providers import lg
from navig_home.providers.base import ProviderError

README = Path(__file__).resolve().parents[1] / "README.md"


# ── fakes for wideq ──────────────────────────────────────────────────────


class FakeEnum:
    def __init__(self, name: str) -> None:
        self.name = name

    def __str__(self) -> str:
        return self.name


class FakeInfo:
    def __init__(self, device_id: str, name: str, type_name: str,
                 model: str = "F4WV509S2E") -> None:
        self.id = device_id
        self.name = name
        self.type = FakeEnum(type_name)
        self.model_id = model


class FakeGateway:
    def __init__(self) -> None:
        self.country = "FR"

    def oauth_url(self) -> str:
        return "https://auth.example.lge.com/login?country=FR"


class FakeAuth:
    refresh_token = "refresh-token-value"

    @classmethod
    def from_url(cls, gateway, url):
        if "access_token=" not in url:
            raise KeyError("access_token")
        return cls()


class FakeWideqClient:
    def __init__(self, country="FR", language="fr-FR", refresh=None) -> None:
        self.country = country
        self.language = language
        self.gateway = FakeGateway()

    @classmethod
    def from_token(cls, refresh_token, country, language):
        return cls(country=country, language=language, refresh=refresh_token)

    @property
    def devices(self):
        return [FakeInfo("lg-washer-id", "Washer", "WASHER"),
                FakeInfo("lg-dryer-id", "Dryer", "DRYER"),
                FakeInfo("lg-dish-id", "DishWasher", "DISHWASHER"),
                FakeInfo("lg-fridge-id", "Fridge", "REFRIGERATOR")]


FAKE_WIDEQ = SimpleNamespace(Client=FakeWideqClient, Auth=FakeAuth)


class FakeStatus:
    def __init__(self, state: str, remaining: int = 95, error: str = "") -> None:
        self.state = FakeEnum(state)
        self.previous_state = FakeEnum("RUNNING")
        self.remaining_time = remaining
        self.initial_time = 150
        self.course = "Cotton"
        self.smart_course = "Mixed"
        self.error = error


class FakeDeviceObject:
    def __init__(self, statuses, info: FakeInfo | None = None) -> None:
        self.statuses = list(statuses)
        self.started = 0
        self.stopped = 0
        self.device = info or FakeInfo("lg-washer-id", "Washer", "WASHER")

    def monitor_start(self) -> None:
        self.started += 1

    def monitor_stop(self) -> None:
        self.stopped += 1

    def poll(self):
        if self.statuses:
            return self.statuses.pop(0)
        return None


class FakedClient:
    def __init__(self, device_obj=None) -> None:
        self.gateway = FakeGateway()
        self._device_obj = device_obj

    def get_device_obj(self, device_id):
        return self._device_obj


# ── session store ────────────────────────────────────────────────────────


def test_session_roundtrip_stores_only_the_refresh_token(tmp_path):
    target = tmp_path / "lg" / "session.json"
    lg.write_session("refresh-token-value", country="fr", language="fr-FR",
                     path=target)
    data = lg.read_session(target)
    assert data["refresh_token"] == "refresh-token-value"
    assert data["country"] == "FR"
    assert data["language"] == "fr-FR"
    assert data["version"] == lg.SESSION_VERSION
    summary = lg.session_summary(target)
    assert summary["stored"] is True
    assert summary["country"] == "FR"
    assert "refresh-token-value" not in json.dumps(summary)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not enforced on Windows")
def test_session_file_is_owner_only(tmp_path):
    target = tmp_path / "lg" / "session.json"
    lg.write_session("refresh-token-value", path=target)
    mode = stat.S_IMODE(target.stat().st_mode)
    assert mode == 0o600


def test_a_missing_or_broken_session_reads_as_none(tmp_path):
    target = tmp_path / "session.json"
    assert lg.read_session(target) is None
    target.write_text("not json", encoding="utf-8")
    assert lg.read_session(target) is None
    target.write_text("{}", encoding="utf-8")
    assert lg.read_session(target) is None


def test_clearing_the_session_reports_whether_it_existed(tmp_path):
    target = tmp_path / "session.json"
    assert lg.clear_session(target) is False
    lg.write_session("refresh-token-value", path=target)
    assert lg.clear_session(target) is True
    assert target.exists() is False


def test_logout_removes_the_stored_signin(tmp_path):
    lg.write_session("refresh-token-value", path=tmp_path / "session.json")
    payload = lg.logout(tmp_path / "session.json")
    assert payload["removed"] is True
    assert lg.read_session(tmp_path / "session.json") is None


def test_an_empty_refresh_token_is_refused(tmp_path):
    with pytest.raises(NotConfigured):
        lg.write_session("", path=tmp_path / "session.json")


def test_session_path_uses_the_lg_directory(isolated_home):
    assert lg.session_path() == isolated_home / "lg" / "session.json"
    assert paths.lg_session_path().name == "session.json"
    assert "lg_session" in paths.describe()


# ── login ────────────────────────────────────────────────────────────────


def test_login_stores_the_token_and_never_returns_it(tmp_path):
    opened: list[str] = []
    shown: list[str] = []
    payload = lg.login(
        "FR",
        prompt=lambda: "https://auth.example/cb?access_token=abc&refresh_token=secret",
        opener=opened.append,
        on_url=shown.append,
        wideq_module=FAKE_WIDEQ,
        session_file=tmp_path / "session.json",
    )
    assert opened and opened[0].startswith("https://auth.example.lge.com")
    assert shown == opened
    assert payload["devices"] == 4
    assert "secret" not in json.dumps(payload)
    assert lg.read_session(tmp_path / "session.json")["refresh_token"] == \
        "refresh-token-value"


def test_login_rejects_a_callback_without_tokens(tmp_path):
    with pytest.raises(ProviderError) as excinfo:
        lg.login("FR", prompt=lambda: "https://auth.example/nothing",
                 opener=lambda url: None, wideq_module=FAKE_WIDEQ,
                 session_file=tmp_path / "session.json")
    assert "access/refresh tokens" in str(excinfo.value)


def test_login_rejects_an_empty_callback(tmp_path):
    with pytest.raises(UsageError):
        lg.login("FR", prompt=lambda: "", opener=lambda url: None,
                 wideq_module=FAKE_WIDEQ, session_file=tmp_path / "session.json")


def test_login_says_how_to_install_wideq(monkeypatch, tmp_path):
    def missing():
        raise NotConfigured("wideq missing", 'pip install "navig-home[lg]"')

    monkeypatch.setattr(lg, "_wideq", missing)
    with pytest.raises(NotConfigured) as excinfo:
        lg.login("FR", prompt=lambda: "", opener=lambda url: None,
                 session_file=tmp_path / "session.json")
    assert "navig-home[lg]" in excinfo.value.hint


def test_login_region_defaults_and_language():
    assert lg.language_for("FR") == "fr-FR"
    assert lg.language_for("gb") == "en-GB"
    assert lg.language_for("ZZ") == "en-US"
    assert lg.DEFAULT_COUNTRY == "FR"


# ── normalization ────────────────────────────────────────────────────────


def test_kind_of_reads_wideq_enums_numbers_and_thingq_names():
    assert lg.kind_of(FakeEnum("WASHER")) == "washer"
    assert lg.kind_of(FakeEnum("DRYER")) == "dryer"
    assert lg.kind_of(FakeEnum("DISHWASHER")) == "dishwasher"
    assert lg.kind_of(201) == "washer"
    assert lg.kind_of(202) == "dryer"
    assert lg.kind_of(204) == "dishwasher"
    assert lg.kind_of("DEVICE_WASHER") == "washer"
    assert lg.kind_of("DEVICE_DISH_WASHER") == "dishwasher"
    assert lg.kind_of("DEVICE_WASHCOMBO_MAIN") == "washer"
    assert lg.kind_of("DEVICE_WASHTOWER_DRYER") == "dryer"
    assert lg.kind_of("DEVICE_REFRIGERATOR") == "other"
    assert lg.kind_of(None) == "other"


def test_normalize_wideq_device():
    row = lg.normalize_wideq_device(FakeInfo("id-1", "Washer", "WASHER"))
    assert row == {"id": "id-1", "name": "Washer", "kind": "washer",
                   "model": "F4WV509S2E", "type": "WASHER", "backend": "wideq"}


def test_normalize_thinq_device_reads_device_info():
    row = lg.normalize_thinq_device({
        "deviceId": "t-1",
        "deviceInfo": {"alias": "DishWasher", "deviceType": "DEVICE_DISH_WASHER",
                       "modelName": "XD3"},
    })
    assert row["kind"] == "dishwasher"
    assert row["name"] == "DishWasher"
    assert row["model"] == "XD3"
    assert row["backend"] == "thinq"


def test_normalize_devices_filters_unsupported_and_duplicates():
    rows = [
        {"id": "a", "name": "Washer", "kind": "washer"},
        {"id": "a", "name": "Washer again", "kind": "washer"},
        {"id": "b", "name": "Fridge", "kind": "other"},
        {"id": "c", "name": "Dryer", "kind": "dryer"},
    ]
    normalized = lg.normalize_devices(rows)
    assert [row["id"] for row in normalized] == ["c", "a"]
    assert normalized[0]["kind"] == "dryer"


def test_format_minutes_and_canonical_state():
    assert lg.format_minutes(95) == "1h 35m"
    assert lg.format_minutes(7) == "7m"
    assert lg.format_minutes(None) == "—"
    assert lg.canonical_state("RUNNING") == "running"
    assert lg.canonical_state("POWER_OFF") == "off"
    assert lg.canonical_state("END") == "finished"
    assert lg.canonical_state("PAUSE") == "paused"
    assert lg.canonical_state("", "E1") == "error"
    assert lg.canonical_state("") == "unknown"


def test_ready_explains_every_missing_piece(monkeypatch):
    monkeypatch.setattr(lg, "wideq_installed", lambda: False)
    monkeypatch.setattr(lg, "thinq_installed", lambda: False)
    monkeypatch.setattr(lg, "read_session", lambda path=None: None)
    state = lg.ready()
    assert state.ready is False
    assert "navig home connect lg" in state.hint

    monkeypatch.setattr(lg, "wideq_installed", lambda: True)
    state = lg.ready()
    assert state.ready is False
    assert "navig home connect lg" in state.hint

    monkeypatch.setattr(lg, "read_session", lambda path=None: {"country": "FR"})
    state = lg.ready()
    assert state.ready is True
    assert "status only" in state.detail


def test_ready_with_pat_but_no_thinqconnect(monkeypatch):
    monkeypatch.setenv(lg.PAT_ENV, "pat-value")
    monkeypatch.setattr(lg, "wideq_installed", lambda: False)
    monkeypatch.setattr(lg, "thinq_installed", lambda: False)
    monkeypatch.setattr(lg, "read_session", lambda path=None: None)
    state = lg.ready()
    assert state.ready is False
    assert "navig-home[lg-control]" in state.hint


def test_ready_with_pat_and_thinqconnect(monkeypatch):
    monkeypatch.setenv(lg.PAT_ENV, "pat-value")
    monkeypatch.setattr(lg, "wideq_installed", lambda: True)
    monkeypatch.setattr(lg, "thinq_installed", lambda: True)
    monkeypatch.setattr(lg, "read_session", lambda path=None: {"country": "FR"})
    state = lg.ready()
    assert state.ready is True
    assert "ThinQ Connect token" in state.detail


def test_client_id_is_stable_and_not_a_token():
    first = lg.client_id()
    second = lg.client_id()
    assert first == second
    assert len(first) == 36
    assert "pat" not in first.lower()


# ── wideq reads ──────────────────────────────────────────────────────────


def test_wideq_devices_normalizes_the_appliances(monkeypatch):
    monkeypatch.setattr(lg, "_wideq", lambda: FAKE_WIDEQ)
    rows = lg.list_wideq_devices(session={"refresh_token": "refresh-token-value",
                                          "country": "FR",
                                          "language": "fr-FR"})
    assert [row["kind"] for row in rows] == ["dishwasher", "dryer", "washer"]
    assert {row["id"] for row in rows} == {"lg-washer-id", "lg-dryer-id",
                                           "lg-dish-id"}
    assert all(row["backend"] == "wideq" for row in rows)


def test_wideq_devices_without_a_session_explains_login():
    with pytest.raises(NotConfigured) as excinfo:
        lg.list_wideq_devices(session=None, wideq_module=FAKE_WIDEQ)
    assert "lg login" in excinfo.value.hint


def test_wideq_status_polls_the_monitor_and_normalizes(monkeypatch):
    device_obj = FakeDeviceObject([None, FakeStatus("RUNNING", 95)])
    monkeypatch.setattr(lg, "_wideq", lambda: SimpleNamespace(
        Client=SimpleNamespace(from_token=lambda *args: FakedClient(device_obj)),
        Auth=FakeAuth))
    monkeypatch.setattr(lg, "read_session", lambda path=None: {"refresh_token": "r"})
    sleeps: list[float] = []
    device = SimpleNamespace(id="washer", dev_id="lg-washer-id", name="Washer")
    state = lg.wideq_status(device, delay=1.0, sleep=sleeps.append)
    assert device_obj.started == 1
    assert device_obj.stopped == 1
    assert sleeps == [1.0]
    assert state["power"] == "on"
    assert state["state"] == "running"
    assert state["remaining_minutes"] == 95
    attributes = state["attributes"]
    assert attributes["backend"] == "wideq"
    assert attributes["course"] == "Cotton"
    assert attributes["remaining"] == "1h 35m"
    assert attributes["kind"] == "washer"


def test_wideq_status_never_reports_a_pending_monitor_as_a_state(monkeypatch):
    device_obj = FakeDeviceObject([])
    monkeypatch.setattr(lg, "_wideq", lambda: SimpleNamespace(
        Client=SimpleNamespace(from_token=lambda *args: FakedClient(device_obj)),
        Auth=FakeAuth))
    monkeypatch.setattr(lg, "read_session", lambda path=None: {"refresh_token": "r"})
    device = SimpleNamespace(id="washer", dev_id="lg-washer-id", name="Washer")
    with pytest.raises(ProviderError) as excinfo:
        lg.wideq_status(device, attempts=2, delay=0.0, sleep=lambda _s: None)
    assert "did not report status" in str(excinfo.value)
    assert device_obj.stopped == 1


def test_wideq_status_without_a_device_id_says_what_to_run(monkeypatch):
    monkeypatch.setattr(lg, "_wideq", lambda: FAKE_WIDEQ)
    monkeypatch.setattr(lg, "read_session", lambda path=None: {"refresh_token": "r"})
    device = SimpleNamespace(id="washer", dev_id="", name="Washer")
    with pytest.raises(NotConfigured) as excinfo:
        lg.wideq_status(device)
    assert "lg devices" in excinfo.value.hint


def test_wideq_status_unknown_device_id(monkeypatch):
    monkeypatch.setattr(lg, "_wideq", lambda: SimpleNamespace(
        Client=SimpleNamespace(from_token=lambda *args: FakedClient(None)),
        Auth=FakeAuth))
    monkeypatch.setattr(lg, "read_session", lambda path=None: {"refresh_token": "r"})
    device = SimpleNamespace(id="washer", dev_id="unknown", name="Washer")
    with pytest.raises(ProviderError) as excinfo:
        lg.wideq_status(device)
    assert "no device with id" in str(excinfo.value)


# ── ThinQ status ─────────────────────────────────────────────────────────

THINQ_DEVICES = [
    {"deviceId": "t-washer", "deviceInfo": {"alias": "Washer",
                                           "deviceType": "DEVICE_WASHER",
                                           "modelName": "F4WV509S2E"}},
    {"deviceId": "t-dish", "deviceInfo": {"alias": "DishWasher",
                                         "deviceType": "DEVICE_DISH_WASHER",
                                         "modelName": "XD3"}},
]


def test_status_from_thinq_maps_timer_state_and_course():
    payload = {
        "runState": {"currentState": "RUNNING"},
        "timer": {"remainHour": 1, "remainMinute": 2,
                  "totalHour": 2, "totalMinute": 0},
        "operation": {"washerOperationMode": "COTTON"},
        "dishWashingCourse": {"currentDishWashingCourse": "Auto"},
    }
    state = lg.status_from_thinq(payload, kind="washer", model="F4WV")
    assert state["power"] == "on"
    assert state["state"] == "running"
    assert state["remaining_minutes"] == 62
    assert state["attributes"]["remaining"] == "1h 02m"
    assert state["attributes"]["mode"] == "COTTON"
    assert state["attributes"]["course"] == "Auto"
    assert state["attributes"]["backend"] == "thinq"


def test_status_from_thinq_reads_location_scoped_lists():
    payload = [
        {"location": {"locationName": "MAIN"},
         "runState": {"currentState": "END"}, "timer": {"remainHour": 0,
                                                        "remainMinute": 0}},
        {"location": {"locationName": "MAIN"}, "error": "E1"},
    ]
    state = lg.status_from_thinq(payload, kind="dishwasher")
    assert state["state"] == "error"
    assert state["attributes"]["error"] == "E1"


def test_thinq_status_matches_by_alias_when_the_ids_differ(monkeypatch):
    calls: dict[str, object] = {}
    monkeypatch.setattr(lg, "_thinq_module", lambda: SimpleNamespace())
    monkeypatch.setattr(lg, "pat_token", lambda: "pat-value")
    monkeypatch.setattr(lg, "list_thinq_devices",
                        lambda **kwargs: lg.normalize_devices([
                            lg.normalize_thinq_device(entry) for entry in THINQ_DEVICES]))

    def fake_run(module, token, country, action):
        calls["token"] = token
        return {"runState": {"currentState": "RUNNING"},
                "timer": {"remainHour": 0, "remainMinute": 9}}

    monkeypatch.setattr(lg, "_run_thinq", fake_run)
    device = SimpleNamespace(id="washer", dev_id="legacy-id", name="Washer")
    state = lg.thinq_status(device)
    assert calls["token"] == "pat-value"
    assert state["remaining_minutes"] == 9
    assert state["attributes"]["backend"] == "thinq"


def test_thinq_status_reports_an_id_that_the_pat_does_not_list(monkeypatch):
    monkeypatch.setattr(lg, "pat_token", lambda: "pat-value")
    monkeypatch.setattr(lg, "list_thinq_devices", lambda **kwargs: [])
    device = SimpleNamespace(id="washer", dev_id="legacy-id", name="Washer")
    with pytest.raises(ProviderError) as excinfo:
        lg.thinq_status(device)
    assert "ids can differ" in excinfo.value.hint or "does not list" in str(excinfo.value)


def test_thinq_status_without_a_pat_is_configuration(monkeypatch):
    monkeypatch.delenv(lg.PAT_ENV, raising=False)
    device = SimpleNamespace(id="washer", dev_id="x", name="Washer")
    with pytest.raises(NotConfigured) as excinfo:
        lg.thinq_status(device)
    assert "navig home connect lg" in excinfo.value.hint


# ── ThinQ control ────────────────────────────────────────────────────────

WASHER_PROFILE = {
    "property": [
        {"location": {"locationName": "MAIN"},
         "operation": {"washerOperationMode": {
             "type": "enum", "mode": ["r", "w"],
             "value": {"r": ["START", "PAUSE", "STOP"],
                       "w": ["START", "PAUSE", "STOP"]}}},
         "runState": {"currentState": {"type": "string", "mode": ["r"]}},
         "timer": {"remainHour": {"type": "number", "mode": ["r"]}}},
    ]
}


def test_control_plan_builds_the_location_scoped_payload():
    payload = lg.control_plan(WASHER_PROFILE, "washer", "start")
    assert payload == {"location": {"locationName": "MAIN"},
                       "operation": {"washerOperationMode": "START"}}
    assert lg.control_plan(WASHER_PROFILE, "washer", "pause")["operation"] == \
        {"washerOperationMode": "PAUSE"}


def test_control_plan_reads_a_flat_property_mapping():
    profile = {"property": {"operation": {"dryerOperationMode": {
        "type": "enum", "mode": ["r", "w"],
        "value": {"w": ["START", "STOP"]}}}}}
    assert lg.control_plan(profile, "dryer", "stop") == \
        {"operation": {"dryerOperationMode": "STOP"}}


def test_control_plan_refuses_an_unsupported_command_with_the_supported_set():
    profile = {"property": [{"operation": {"washerOperationMode": {
        "type": "enum", "mode": ["r", "w"],
        "value": {"w": ["START", "STOP"]}}}}]}
    with pytest.raises(ProviderError) as excinfo:
        lg.control_plan(profile, "washer", "pause")
    assert "supported: START, STOP" in str(excinfo.value)


def test_control_plan_refuses_a_read_only_operation():
    profile = {"property": [{"operation": {"washerOperationMode": {
        "type": "enum", "mode": ["r"], "value": {"r": ["START"]}}}}]}
    with pytest.raises(ProviderError) as excinfo:
        lg.control_plan(profile, "washer", "start")
    assert "read-only" in str(excinfo.value)


def test_control_plan_refuses_a_model_without_the_control():
    with pytest.raises(ProviderError) as excinfo:
        lg.control_plan({"property": {}}, "washer", "start")
    assert "does not expose" in str(excinfo.value)


def test_control_plan_rejects_an_unknown_kind():
    with pytest.raises(ProviderError):
        lg.control_plan({}, "other", "start")


def test_control_sends_a_validated_payload(monkeypatch):
    monkeypatch.setattr(lg, "_thinq_module", lambda: SimpleNamespace())
    monkeypatch.setattr(lg, "pat_token", lambda: "pat-value")
    monkeypatch.setattr(lg, "list_thinq_devices",
                        lambda **kwargs: lg.normalize_devices([
                            lg.normalize_thinq_device(entry) for entry in THINQ_DEVICES]))
    calls: list[list] = []

    def fake_run(module, token, country, action):
        calls.append([token, country])
        return WASHER_PROFILE if len(calls) == 1 else {"result": "ok"}

    monkeypatch.setattr(lg, "_run_thinq", fake_run)
    device = SimpleNamespace(id="washer", dev_id="t-washer", name="Washer")
    result = lg.control(device, "start")
    assert result["command"] == "start"
    assert result["payload"] == {"location": {"locationName": "MAIN"},
                                 "operation": {"washerOperationMode": "START"}}
    assert result["backend"] == "thinqconnect"
    assert len(calls) == 2


def test_control_requires_a_pat(monkeypatch):
    monkeypatch.delenv(lg.PAT_ENV, raising=False)
    device = SimpleNamespace(id="washer", dev_id="x", name="Washer")
    with pytest.raises(NotConfigured) as excinfo:
        lg.control(device, "start")
    assert "navig home connect lg" in excinfo.value.hint


def test_control_requires_the_thinqconnect_extra(monkeypatch):
    monkeypatch.setenv(lg.PAT_ENV, "pat-value")

    def missing():
        raise NotConfigured("thinqconnect missing", 'pip install "navig-home[lg-control]"')

    monkeypatch.setattr(lg, "_thinq_module", missing)
    device = SimpleNamespace(id="washer", dev_id="x", name="Washer")
    with pytest.raises(NotConfigured) as excinfo:
        lg.control(device, "start")
    assert "lg-control" in excinfo.value.hint


def test_control_rejects_an_unknown_command():
    device = SimpleNamespace(id="washer", dev_id="x", name="Washer")
    with pytest.raises(UsageError):
        lg.control(device, "run")


def test_control_with_the_fake_api_runner(monkeypatch):
    """A full control call through ``_run_thinq`` with a scripted ThinQApi."""
    monkeypatch.setenv(lg.PAT_ENV, "pat-value")
    monkeypatch.setattr(lg, "_thinq_module", lambda: SimpleNamespace(ThinQApi=object))
    monkeypatch.setattr(lg, "list_thinq_devices",
                        lambda **kwargs: lg.normalize_devices([
                            lg.normalize_thinq_device(entry) for entry in THINQ_DEVICES]))

    class FakeApi:
        def __init__(self, profile, response):
            self.profile = profile
            self.response = response

        async def async_get_device_profile(self, device_id):
            return self.profile

        async def async_post_device_control(self, device_id, payload):
            self.response.append([device_id, payload])
            return {"ok": True}

    captured: list = []
    profile = WASHER_PROFILE
    response: list = []

    def fake_runner(module, token, country, action):
        return asyncio.run(action(FakeApi(profile, response)))

    monkeypatch.setattr(lg, "_run_thinq", fake_runner)
    device = SimpleNamespace(id="washer", dev_id="t-washer", name="Washer")
    result = lg.control(device, "stop")
    assert response[0][0] == "t-washer"
    assert response[0][1]["operation"]["washerOperationMode"] == "STOP"
    assert captured == []
    assert result["payload"]["operation"]["washerOperationMode"] == "STOP"


# ── provider interface ───────────────────────────────────────────────────


def test_state_without_any_backend_names_the_two_paths(monkeypatch):
    monkeypatch.delenv(lg.PAT_ENV, raising=False)
    monkeypatch.setattr(lg, "read_session", lambda path=None: None)
    device = SimpleNamespace(id="washer", dev_id="x", name="Washer")
    with pytest.raises(NotConfigured) as excinfo:
        lg.state(device)
    assert "navig home connect lg" in excinfo.value.hint


def test_state_uses_the_pat_first_and_falls_back_to_wideq(monkeypatch):
    monkeypatch.setenv(lg.PAT_ENV, "pat-value")
    monkeypatch.setattr(lg, "thinq_installed", lambda: True)
    monkeypatch.setattr(lg, "wideq_installed", lambda: True)
    monkeypatch.setattr(lg, "read_session", lambda path=None: {"refresh_token": "r"})
    calls: list[str] = []

    def failing(_device):
        calls.append("thinq")
        raise ProviderError("ThinQ Connect call failed")

    def working(_device):
        calls.append("wideq")
        return {"power": "off", "state": "off", "attributes": {}}

    monkeypatch.setattr(lg, "thinq_status", failing)
    monkeypatch.setattr(lg, "wideq_status", working)
    device = SimpleNamespace(id="washer", dev_id="x", name="Washer")
    assert lg.state(device)["state"] == "off"
    assert calls == ["thinq", "wideq"]


def test_state_reports_the_pat_error_when_there_is_no_legacy_session(monkeypatch):
    monkeypatch.setenv(lg.PAT_ENV, "pat-value")
    monkeypatch.setattr(lg, "thinq_installed", lambda: True)
    monkeypatch.setattr(lg, "wideq_installed", lambda: False)
    monkeypatch.setattr(lg, "read_session", lambda path=None: None)

    def failing(_device):
        raise ProviderError("pat rejected")

    monkeypatch.setattr(lg, "thinq_status", failing)
    device = SimpleNamespace(id="washer", dev_id="x", name="Washer")
    with pytest.raises(ProviderError):
        lg.state(device)


def test_power_maps_to_start_and_stop(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(lg, "control", lambda device, command: calls.append(command)
                        or {"ok": True})
    device = SimpleNamespace(id="washer")
    lg.power(device, True)
    lg.power(device, False)
    assert calls == ["start", "stop"]


def test_toggle_reads_the_state_first(monkeypatch):
    monkeypatch.setattr(lg, "state", lambda device: {"power": "on"})
    monkeypatch.setattr(lg, "power", lambda device, on: {"on": on})
    assert lg.toggle(SimpleNamespace(id="washer")) == {"on": False}


def test_apply_only_accepts_cycle_commands(monkeypatch):
    monkeypatch.setattr(lg, "control", lambda device, command: {"command": command})
    assert lg.apply(SimpleNamespace(id="washer"), {"command": "start"})["command"] == \
        "start"
    with pytest.raises(ProviderError) as excinfo:
        lg.apply(SimpleNamespace(id="washer"), {"brightness": 10})
    assert "start/pause/stop" in str(excinfo.value)


def test_vacuum_action_refuses_an_appliance():
    with pytest.raises(ProviderError):
        lg.vacuum_action(SimpleNamespace(id="washer"), "start")


def test_devices_lists_through_the_active_backend(monkeypatch):
    monkeypatch.setattr(lg, "active_backend", lambda: "thinq")
    monkeypatch.setattr(lg, "list_thinq_devices", lambda **kwargs: [{"id": "t"}])
    assert lg.devices() == [{"id": "t"}]
    monkeypatch.setattr(lg, "active_backend", lambda: "")
    monkeypatch.setattr(lg, "read_session", lambda path=None: {"refresh_token": "r"})
    monkeypatch.setattr(lg, "list_wideq_devices", lambda: [{"id": "w"}])
    assert lg.devices() == [{"id": "w"}]


def test_devices_with_no_backend_explains_both_paths(monkeypatch):
    monkeypatch.setattr(lg, "active_backend", lambda: "")
    monkeypatch.setattr(lg, "read_session", lambda path=None: None)
    with pytest.raises(NotConfigured) as excinfo:
        lg.devices()
    assert "navig home connect lg" in excinfo.value.hint


def test_check_reports_through_the_configured_backend(monkeypatch):
    monkeypatch.setattr(lg, "active_backend", lambda: "wideq")
    monkeypatch.setattr(lg, "list_wideq_devices", lambda: [{"id": "a"}, {"id": "b"}])
    assert lg.check()["message"].startswith("legacy LG sign-in · 2")


# ── documentation hygiene ────────────────────────────────────────────────


def test_readme_has_no_real_owner_ips():
    text = README.read_text(encoding="utf-8")
    assert "192.168.1." not in text
    assert "192.168.144." not in text
    assert "192.168.5." not in text
    assert "192.168.241." not in text
    assert "D8:E3:5E" not in text
    assert "B8:16:5F" not in text
    # Documentation ranges are allowed and used.
    assert "192.0.2." in text or "198.51.100." in text or "203.0.113." in text
