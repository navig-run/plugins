"""Somneo (local HTTPS JSON) and PJLink (TCP 4352): protocol fakes, no devices."""

from __future__ import annotations

import contextlib
import hashlib

import pytest

from navig_home.errors import NotConfigured
from navig_home.inventory import Device
from navig_home.providers import pjlink, somneo
from navig_home.providers.base import ProviderError

# ── Somneo ───────────────────────────────────────────────────────────────


def _somneo_device(**overrides) -> Device:
    data = {
        "id": "wake-light",
        "name": "Somneo",
        "kind": "light",
        "provider": "somneo",
        "address": "192.0.2.60",
        "model": "HF3670/12",
        "alarm": "alarm0",
        "capabilities": ["power", "brightness"],
    }
    data.update(overrides)
    return Device(**data)


class FakeSomneo:
    """A scripted Somneo local API."""

    def __init__(self, model: str = "HF3670/12") -> None:
        self.model = model
        self.calls: list[tuple[str, str, object]] = []
        self.light = {"onoff": False, "ngtlt": False, "ltlvl": 0}
        self.status = {"wusts": 257, "dspon": True, "brght": 3}
        self.sensors = {"mstmp": 21.5, "msrhu": 48, "mslux": 12, "mssnd": 30}
        self.themes = {"0": {"name": "Sunny day"}, "1": {"name": "Island red"},
                       "2": {"name": "Nordic white"}}
        self.sounds = {"0": {"name": "Forest birds"}, "1": {"name": "Summer birds"}}
        self.unsupported = False

    def __call__(self, host, method, path, payload=None, **kwargs):
        self.calls.append((method.upper(), path, payload))
        if self.unsupported:
            raise somneo.SomneoUnreachable("connection refused", somneo.FALLBACK_HINT)
        if method.upper() == "GET":
            if path == "wulgt":
                return dict(self.light)
            if path == "wusts":
                return dict(self.status)
            if path == "wusrd":
                return dict(self.sensors)
            if path == "files/lightthemes":
                return dict(self.themes)
            if path == "files/wakeup":
                return dict(self.sounds)
            if path == "files/dusklightthemes":
                return dict(self.themes)
            if path == "files/winddowndusk":
                return dict(self.sounds)
            if path == "wudsk":
                return {"onoff": False, "durat": 30, "ctype": 0, "snddv": "off"}
            if path == "wualm/aenvs":
                return {"prfen": [1, 0], "prfvs": [True, False]}
            if path == "wualm/aalms":
                return {"almhr": [7, 9], "almmn": [0, 30], "daynm": [62, 0]}
            raise AssertionError(f"unexpected GET {path}")
        # PUTs are recorded only
        if path == "wulgt":
            self.light.update(payload or {})
        if path == "wusts":
            self.status.update(payload or {})
        return {"ok": True}


@pytest.fixture
def fake_somneo(monkeypatch):
    fake = FakeSomneo()

    def raw_get(host, path, timeout=somneo.DEFAULT_TIMEOUT):
        return (f"<root><device><friendlyName>Somneo</friendlyName>"
                f"<modelNumber>{fake.model}</modelNumber>"
                f"<serialNumber>SN-1</serialNumber></device></root>")

    monkeypatch.setattr(somneo, "request", fake)
    monkeypatch.setattr(somneo, "_raw_get", raw_get)
    return fake


def test_somneo_needs_no_package():
    state = somneo.ready()
    assert state.ready is True
    assert "local HTTPS" in state.detail


def test_somneo_probe_verifies_a_known_model(fake_somneo):
    result = somneo.probe(_somneo_device())
    assert result["supported"] is True
    assert result["verified"] is True
    assert result["model"] == "HF3670/12"
    assert result["serial"] == "SN-1"


def test_somneo_probe_marks_a_3650_class_model_unverified(fake_somneo):
    fake_somneo.model = "HF3650/01"
    result = somneo.probe(_somneo_device(entity_id="", address="192.0.2.61"))
    assert result["supported"] is True
    assert result["verified"] is False
    assert result["unverified"] is True
    assert "not in the verified" in result["hint"]


def test_somneo_probe_reports_an_honest_fallback_when_the_api_is_absent(fake_somneo):
    fake_somneo.unsupported = True
    result = somneo.probe(_somneo_device())
    assert result["supported"] is False
    assert "smart plug" in result["fallback"]
    with pytest.raises(NotConfigured) as excinfo:
        somneo.state(_somneo_device())
    assert "does not answer the local JSON API" in str(excinfo.value)
    assert "IR blaster" in excinfo.value.hint


def test_somneo_state_normalises_light_status_and_sensors(fake_somneo):
    fake_somneo.light = {"onoff": True, "ngtlt": False, "ltlvl": 20}
    state = somneo.state(_somneo_device())
    assert state["power"] == "on"
    attributes = state["attributes"]
    assert attributes["brightness_pct"] == 80
    assert attributes["status"] == "light-on"
    assert attributes["temperature"] == 21.5
    assert attributes["humidity"] == 48
    assert attributes["model"] == "HF3670/12"
    assert attributes["api_verified"] is True


def test_somneo_power_puts_the_light_off_and_on(fake_somneo):
    somneo.power(_somneo_device(), True)
    put = [call for call in fake_somneo.calls if call[0] == "PUT"]
    assert put and put[-1][1] == "wulgt"
    assert put[-1][2]["onoff"] is True
    assert put[-1][2]["ngtlt"] is False
    assert fake_somneo.light["onoff"] is True


def test_somneo_brightness_maps_percent_to_the_25_level_scale(fake_somneo):
    payload = somneo.apply(_somneo_device(), {"brightness": 40})
    assert payload["sent"] == {"brightness_pct": 40, "level": 10}
    assert fake_somneo.light["ltlvl"] == 10
    assert fake_somneo.light["onoff"] is True
    somneo.apply(_somneo_device(), {"brightness": 0})
    assert fake_somneo.light["onoff"] is False


def test_somneo_refuses_colour_and_unknown_attributes(fake_somneo):
    with pytest.raises(ProviderError) as excinfo:
        somneo.apply(_somneo_device(), {"color": "#ff8800"})
    assert "sunrise" in excinfo.value.hint
    with pytest.raises(ProviderError):
        somneo.apply(_somneo_device(), {"brightness": 150})


def test_somneo_alarm_programs_time_days_curve_sound_and_enables_it(fake_somneo):
    result = somneo.alarm(
        _somneo_device(), at="07:15", days="workdays", alarm="alarm2",
        level=20, minutes=30, curve="sunny day", sound="off")
    assert result["position"] == 3
    assert result["days"] == ["mon", "tue", "wed", "thu", "fri"]
    puts = [call for call in fake_somneo.calls if call[0] == "PUT"]
    assert [call[2]["prfnr"] for call in puts] == [3, 3, 3, 3]
    assert puts[0][2] == {"prfnr": 3, "almhr": 7, "almmn": 15, "daynm": 62,
                          "prfvs": True}
    assert puts[1][2] == {"prfnr": 3, "ctype": 0, "curve": 20, "durat": 30}
    assert puts[2][2] == {"prfnr": 3, "snddv": "off"}
    assert puts[3][2] == {"prfnr": 3, "prfvs": True, "prfen": True}


def test_somneo_alarm_wake_sound_and_radio(fake_somneo):
    somneo.alarm(_somneo_device(), at="06:30", days="daily", sound="wake-up",
                 channel="forest birds", volume=10)
    wake = [call for call in fake_somneo.calls if call[0] == "PUT"
            and call[2].get("snddv") == "wus"]
    assert wake[0][2]["sndch"] == 1
    assert wake[0][2]["sndlv"] == 10
    fake_somneo.calls.clear()
    somneo.alarm(_somneo_device(), at="06:30", days="weekend", sound="radio",
                 channel="2")
    radio = [call for call in fake_somneo.calls if call[0] == "PUT"
             and call[2].get("snddv") == "fmr"]
    assert radio[0][2]["sndch"] == "2"
    time_put = next(call for call in fake_somneo.calls
                    if call[0] == "PUT" and call[2].get("daynm") == 192)
    assert time_put[2]["daynm"] == 192


def test_somneo_alarm_validates_every_field(fake_somneo):
    with pytest.raises(ProviderError):
        somneo.alarm(_somneo_device(), at="25:00")
    with pytest.raises(ProviderError):
        somneo.alarm(_somneo_device(), at="07:00", days="funday")
    with pytest.raises(ProviderError):
        somneo.alarm(_somneo_device(), at="07:00", level=30)
    with pytest.raises(ProviderError):
        somneo.alarm(_somneo_device(), at="07:00", minutes=2)
    with pytest.raises(ProviderError):
        somneo.alarm(_somneo_device(), at="07:00", curve="lava")
    with pytest.raises(ProviderError):
        somneo.alarm(_somneo_device(), at="07:00", sound="bell")
    with pytest.raises(ProviderError):
        somneo.alarm(_somneo_device(), at="07:00", sound="wake-up", channel="cat")
    with pytest.raises(ProviderError):
        somneo.alarm(_somneo_device(), at="07:00", sound="radio", channel="9")


def test_somneo_alarm_list_summarises_the_slots(fake_somneo):
    payload = somneo.alarm_list(_somneo_device())
    assert [alarm["slot"] for alarm in payload["alarms"]] == ["alarm0", "alarm1"]
    assert payload["alarms"][0]["enabled"] is True
    assert payload["alarms"][0]["time"] == "07:00"
    assert payload["alarms"][0]["days"] == ["mon", "tue", "wed", "thu", "fri"]


def test_somneo_sunrise_ramps_and_sleeps_between_steps(fake_somneo):
    sleeps: list[float] = []
    result = somneo.sunrise(_somneo_device(), minutes=4, steps=4,
                            sleep=sleeps.append)
    assert result["levels"] == [1, 34, 67, 100]
    assert sleeps == [60.0, 60.0, 60.0]
    puts = [call[2] for call in fake_somneo.calls if call[0] == "PUT"]
    assert [entry["ltlvl"] for entry in puts] == [0, 8, 17, 25]


def test_somneo_sunset_and_night_light_and_display(fake_somneo):
    payload = somneo.sunset(_somneo_device(), minutes=30, level=20, curve="island red")
    assert payload["curve"] == "island red"
    dusk = [call for call in fake_somneo.calls if call[0] == "PUT"
            and call[1] == "wudsk"]
    assert dusk[-1][2]["onoff"] is True
    assert dusk[-1][2]["ctype"] == 1
    somneo.night_light(_somneo_device(), True)
    assert fake_somneo.light["ngtlt"] is True
    somneo.set_display(_somneo_device(), always_on=True, brightness=4)
    assert fake_somneo.status["brght"] == 4


def test_somneo_dismiss_and_snooze(fake_somneo):
    somneo.dismiss_alarm(_somneo_device())
    somneo.snooze_alarm(_somneo_device())
    puts = [call for call in fake_somneo.calls if call[0] == "PUT"]
    assert {"disms": True} in [call[2] for call in puts]
    assert {"tapsz": True} in [call[2] for call in puts]


def test_somneo_days_helpers():
    assert somneo.days_to_int("daily") == 254
    assert somneo.days_to_int("workdays") == 62
    assert somneo.days_to_int("weekend") == 192
    assert somneo.days_to_int("tomorrow") == 0
    assert somneo.days_to_int(["mon", "wed"]) == 10
    assert somneo.days_list(62) == ["mon", "tue", "wed", "thu", "fri"]
    assert somneo.days_list(0) == ["tomorrow"]


def test_somneo_vacuum_is_refused(fake_somneo):
    with pytest.raises(ProviderError):
        somneo.vacuum_action(_somneo_device(), "start")


# ── PJLink ───────────────────────────────────────────────────────────────


class FakeSocket:
    def __init__(self, data: bytes) -> None:
        self.buffer = data
        self.sent: list[bytes] = []
        self.closed = False

    def recv(self, size: int) -> bytes:
        chunk = self.buffer[:size]
        self.buffer = self.buffer[size:]
        return chunk

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def close(self) -> None:
        self.closed = True


def _pjlink_device(**overrides) -> Device:
    data = {
        "id": "projector",
        "name": "Projector",
        "kind": "media",
        "provider": "pjlink",
        "address": "192.0.2.70",
        "capabilities": ["power"],
    }
    data.update(overrides)
    return Device(**data)


def _session(monkeypatch, script: bytes, *, password: str = ""):
    sock = FakeSocket(script)
    monkeypatch.setattr(pjlink.socket, "create_connection",
                        lambda address, timeout=None: sock)
    return pjlink.PjlinkSession("192.0.2.70", password=password), sock


def test_pjlink_needs_no_package():
    state = pjlink.ready()
    assert state.ready is True
    assert "4352" in state.detail


def test_pjlink_opens_a_no_password_projector(monkeypatch):
    session, sock = _session(monkeypatch, b"PJLINK 0\r")
    session.connect()
    assert session._authenticated is True
    session.close()
    assert sock.closed is True


def test_pjlink_refuses_a_non_pjlink_endpoint(monkeypatch):
    session, _sock = _session(monkeypatch, b"HTTP/1.1 400 Bad Request\r")
    with pytest.raises(ProviderError) as excinfo:
        session.connect()
    assert "not speaking PJLink" in str(excinfo.value)


def test_pjlink_connection_refused_is_actionable(monkeypatch):
    def refuse(address, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(pjlink.socket, "create_connection", refuse)
    with pytest.raises(ProviderError) as excinfo:
        pjlink.PjlinkSession("192.0.2.70").connect()
    assert "could not reach" in str(excinfo.value)


def test_pjlink_password_challenge_is_answered_with_md5(monkeypatch):
    session, sock = _session(monkeypatch, b"PJLINK 1 abcdefgh\r%1POWR=1\r",
                             password="pw")
    session.connect()
    expected = hashlib.md5(b"abcdefghpw").hexdigest().encode() + b"%1POWR ?\r"
    assert sock.sent[0] == expected


def test_pjlink_requires_the_password_when_challenged(monkeypatch):
    session, _sock = _session(monkeypatch, b"PJLINK 1 abcdefgh\r")
    with pytest.raises(NotConfigured) as excinfo:
        session.connect()
    assert "--token-env" in excinfo.value.hint


def test_pjlink_reports_a_failed_authentication(monkeypatch):
    session, _sock = _session(monkeypatch, b"PJLINK 1 abcdefgh\rPJLINK ERRA\r",
                              password="wrong")
    with pytest.raises(ProviderError) as excinfo:
        session.connect()
    assert "rejected the PJLink password" in str(excinfo.value)


def test_pjlink_power_on_and_off_commands(monkeypatch):
    session, sock = _session(monkeypatch, b"PJLINK 0\r%1POWR=OK\r%1POWR=OK\r")
    session.connect()
    session.set_power(True)
    session.set_power(False)
    assert sock.sent == [b"%1POWR 1\r", b"%1POWR 0\r"]
    session.close()


def test_pjlink_status_normalises_the_projector(monkeypatch):
    script = (b"PJLINK 0\r"
              b"%1POWR=1\r%1INPT=31\r%1AVMT=30\r%1LAMP=1200 1\r"
              b"%1ERST=000000\r%1NAME=Projector\r")
    session, _sock = _session(monkeypatch, script)
    monkeypatch.setattr(pjlink, "_session", lambda device: contextlib.nullcontext(session))
    session.connect()
    state = pjlink.state(_pjlink_device())
    assert state["power"] == "on"
    assert state["attributes"]["input"] == "31"
    assert state["attributes"]["lamp_hours"] == [1200]
    assert state["attributes"]["errors"] == {"fan": "ok", "lamp": "ok",
                                             "temperature": "ok", "cover": "ok",
                                             "filter": "ok", "other": "ok"}
    assert state["attributes"]["name"] == "Projector"


def test_pjlink_refusals_map_to_errors(monkeypatch):
    session, _sock = _session(monkeypatch, b"PJLINK 0\r%1POWR=ERR1\r")
    monkeypatch.setattr(pjlink, "_session", lambda device: contextlib.nullcontext(session))
    session.connect()
    with pytest.raises(ProviderError) as excinfo:
        pjlink.power(_pjlink_device(), True)
    assert "undefined command" in str(excinfo.value)


def test_pjlink_input_parsing():
    assert pjlink.parse_input("digital 1") == ("digital", 1)
    assert pjlink.parse_input("hdmi2") == ("digital", 2)
    assert pjlink.parse_input("rgb1") == ("rgb", 1)
    assert pjlink.parse_input("31") == ("digital", 1)
    with pytest.raises(ProviderError):
        pjlink.parse_input("")
    with pytest.raises(ProviderError):
        pjlink.parse_input("coax9")


def test_pjlink_input_set_and_query(monkeypatch):
    session, sock = _session(monkeypatch, b"PJLINK 0\r%1INPT=OK\r%1INPT=32\r")
    session.connect()
    assert session.set_input("digital", 2) == "OK"
    assert sock.sent[-1] == b"%1INPT 32\r"
    assert session.input_state() == "32"


def test_pjlink_mute_set_and_query(monkeypatch):
    session, sock = _session(monkeypatch, b"PJLINK 0\r%1AVMT=OK\r%1AVMT=31\r")
    session.connect()
    assert session.set_mute("video", True) == "OK"
    assert sock.sent[-1] == b"%1AVMT 11\r"
    assert session.mute_state() == "31"
    with pytest.raises(ProviderError):
        session.set_mute("screen", True)


def test_pjlink_lamp_and_error_queries(monkeypatch):
    session, _sock = _session(monkeypatch, b"PJLINK 0\r%1LAMP=1200 1 800 0\r"
                                              b"%1ERST=010000\r")
    session.connect()
    assert session.lamp_state() == [(1200, True), (800, False)]
    assert session.error_state()["lamp"] == "warning"


def test_pjlink_name_and_manufacturer(monkeypatch):
    session, _sock = _session(monkeypatch, b"PJLINK 0\r%1NAME=BigScreen\r"
                                              b"%1INF1=BenQ\r%1INF2=LK935\r")
    session.connect()
    assert session.name() == "BigScreen"
    assert session.manufacturer() == "BenQ"
    assert session.model() == "LK935"


def test_pjlink_toggle_reads_then_switches(monkeypatch):
    session, sock = _session(monkeypatch, b"PJLINK 0\r%1POWR=1\r%1POWR=OK\r")
    monkeypatch.setattr(pjlink, "_session", lambda device: contextlib.nullcontext(session))
    session.connect()
    payload = pjlink.toggle(_pjlink_device())
    assert payload["power"] == "off"
    assert sock.sent[-1] == b"%1POWR 0\r"


def test_pjlink_projector_actions_dispatch(monkeypatch):
    script = (b"PJLINK 0\r"
              b"%1POWR=1\r%1INPT=31\r%1AVMT=30\r%1LAMP=10 1\r%1ERST=000000\r"
              b"%1NAME=P\r" b"%1INPT=OK\r%1AVMT=OK\r%1POWR=OK\r")
    session, _sock = _session(monkeypatch, script)
    monkeypatch.setattr(pjlink, "_session", lambda device: contextlib.nullcontext(session))
    session.connect()
    status = pjlink.projector_action(_pjlink_device(), "status")
    assert status["state"]["power"] == "on"
    assert pjlink.projector_action(_pjlink_device(), "input", "digital 1")["input"] == "OK"
    assert pjlink.projector_action(_pjlink_device(), "mute")["mute"] == "OK"
    assert pjlink.projector_action(_pjlink_device(), "on")["power"] == "on"
    with pytest.raises(ProviderError) as excinfo:
        pjlink.projector_action(_pjlink_device(), "teleport")
    assert "unknown projector action" in str(excinfo.value)


def test_pjlink_toggle_is_refused_while_warming_up(monkeypatch):
    session, _sock = _session(monkeypatch, b"PJLINK 0\r%1POWR=3\r")
    monkeypatch.setattr(pjlink, "_session", lambda device: contextlib.nullcontext(session))
    session.connect()
    with pytest.raises(ProviderError) as excinfo:
        pjlink.toggle(_pjlink_device())
    assert "warm-up" in str(excinfo.value)


def test_pjlink_apply_only_allows_power(monkeypatch):
    session, _sock = _session(monkeypatch, b"PJLINK 0\r%1POWR=OK\r")
    monkeypatch.setattr(pjlink, "_session", lambda device: contextlib.nullcontext(session))
    session.connect()
    with pytest.raises(ProviderError) as excinfo:
        pjlink.apply(_pjlink_device(), {"brightness": 50})
    assert "input|mute" in excinfo.value.hint
    assert pjlink.apply(_pjlink_device(), {"power": True})["power"] == "on"
