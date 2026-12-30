"""Speech, persona lines, and the watch loop's pure diff — no speaker, no network."""

from __future__ import annotations

import random

import pytest

from navig_home import persona, speech, watch
from navig_home.errors import NotConfigured, UsageError
from navig_home.inventory import Device


def _media(device_id: str, room: str) -> Device:
    return Device(id=device_id, name=device_id.title(), room=room, kind="media",
                  provider="ha", entity_id=f"media_player.{device_id}",
                  capabilities=["power", "volume"])


def _light(device_id: str = "desk", room: str = "office") -> Device:
    return Device(id=device_id, name=device_id.title(), room=room, kind="light",
                  provider="ha", entity_id=f"light.{device_id}",
                  capabilities=["power", "brightness"])


# ── speech ───────────────────────────────────────────────────────────────


def test_no_channel_is_ready_without_configuration():
    channels = {
        channel.name: channel
        for channel in speech.channels([_media("kitchen", "kitchen")])
    }
    assert channels["ha-tts"].ready is False
    assert channels["ha-notify"].ready is False
    assert channels["telegram"].ready is False


def test_ha_tts_is_ready_with_a_media_player_and_a_tts_entity(monkeypatch):
    monkeypatch.setenv("HA_URL", "http://ha.local:8123")
    monkeypatch.setenv("HA_TOKEN", "token")
    monkeypatch.setenv("NAVIG_HA_TTS_ENTITY", "tts.google_translate_en_com")
    channels = {
        channel.name: channel
        for channel in speech.channels([_media("kitchen", "kitchen")])
    }
    assert channels["ha-tts"].ready is True
    assert "media_player.kitchen" not in channels["ha-tts"].detail


def test_a_dry_run_plans_the_room_without_sending(monkeypatch):
    monkeypatch.setenv("HA_URL", "http://ha.local:8123")
    monkeypatch.setenv("HA_TOKEN", "token")

    def explode(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("a dry run sent something")

    payload = speech.speak("Dinner is ready", devices=[_media("kitchen", "kitchen")],
                           room="kitchen", tts="tts.engine", dry_run=True,
                           ha_sender=explode, telegram_sender=explode)
    assert payload["dry_run"] is True
    assert payload["delivered"] == []
    assert payload["would"][0]["target"] == "media_player.kitchen"


def test_speak_delivers_through_the_ha_tts_payload():
    seen = {}

    def sender(message, media_player, tts):
        seen.update(message=message, media_player=media_player, tts=tts)
        return {"provider": "ha"}

    payload = speech.speak("Movie mode", devices=[_media("kitchen", "kitchen")],
                           tts="tts.engine", ha_sender=sender)
    assert seen == {"message": "Movie mode", "media_player": "media_player.kitchen",
                    "tts": "tts.engine"}
    assert payload["delivered"][0]["channel"] == "ha-tts"


def test_room_filter_selects_only_that_room():
    seen: list[str] = []

    def sender(message, media_player, tts):
        seen.append(media_player)
        return {}

    devices = [_media("kitchen", "kitchen"), _media("office", "office")]
    speech.speak("Focus mode", devices=devices, room="office", tts="tts.engine",
                 ha_sender=sender)
    assert seen == ["media_player.office"]


def test_a_room_without_speakers_names_the_rooms_that_have_them():
    with pytest.raises(UsageError) as excinfo:
        speech.speak("Hello", devices=[_media("kitchen", "kitchen")], room="attic",
                     tts="tts.engine", ha_sender=lambda *a: {})
    assert "kitchen" in excinfo.value.hint


def test_speak_falls_back_to_telegram_when_no_speaker_exists(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    sent = {}
    payload = speech.speak(
        "The vacuum is stuck", devices=[],
        telegram_sender=lambda token, chat, text: sent.update(
            token=token, chat=chat, text=text) or {"channel": "telegram"})
    assert sent == {"token": "bot-token", "chat": "12345", "text": "The vacuum is stuck"}
    assert payload["delivered"][0]["channel"] == "telegram"


def test_a_vault_only_bot_token_reaches_the_telegram_fallback(monkeypatch):
    """Env and config hold no token; the one NAVIG core resolves (vault, .env) still counts."""
    from navig_home.providers import base

    monkeypatch.setattr(base, "shared_telegram_token", lambda: "vault-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    assert base.telegram_target() == ("vault-token", "12345")


def test_the_environment_bot_token_wins_over_the_shared_one(monkeypatch):
    from navig_home.providers import base

    monkeypatch.setattr(base, "shared_telegram_token", lambda: "vault-token")
    monkeypatch.setenv("NAVIG_TELEGRAM_BOT_TOKEN", "env-token")
    assert base.telegram_target()[0] == "env-token"


def test_ha_notify_is_the_fallback_without_tts(monkeypatch):
    monkeypatch.setenv("HA_URL", "http://ha.local:8123")
    monkeypatch.setenv("HA_TOKEN", "token")
    monkeypatch.setenv("NAVIG_HA_NOTIFY_SERVICE", "ha_notify")
    from navig_home.providers import ha

    calls = []
    monkeypatch.setattr(ha, "call_service",
                        lambda domain, service, data: calls.append((domain, service, data)))
    payload = speech.speak("Dinner", devices=[_media("kitchen", "kitchen")])
    assert calls == [("notify", "ha_notify", {"message": "Dinner"})]
    assert payload["delivered"][0]["channel"] == "ha-notify"


def test_a_failed_channel_is_reported_not_swallowed():
    def sender(message, media_player, tts):
        raise RuntimeError("speaker offline")

    with pytest.raises(NotConfigured) as excinfo:
        speech.speak("Hello", devices=[_media("kitchen", "kitchen")], tts="tts.engine",
                     ha_sender=sender)
    assert "speaker offline" in str(excinfo.value)


def test_nothing_speaks_without_a_channel():
    with pytest.raises(NotConfigured) as excinfo:
        speech.speak("Hello", devices=[])
    assert "TTS" in excinfo.value.hint
    assert "TELEGRAM" in excinfo.value.hint


def test_empty_and_oversized_lines_are_refused():
    with pytest.raises(UsageError):
        speech.speak("   ", devices=[])
    with pytest.raises(UsageError) as excinfo:
        speech.speak("x" * 600, devices=[])
    assert "limit" in str(excinfo.value)


# ── persona ──────────────────────────────────────────────────────────────


def test_the_default_persona_speaks_without_a_file():
    voice = persona.load()
    assert voice.name == "Home"
    assert persona.line(voice, "vacuum_started", name="Aspirateur") == \
        "Aspirateur has started cleaning — give it room."


def test_a_persona_file_overrides_events_and_keeps_the_rest():
    from navig_home import paths

    paths.ensure_dir()
    paths.persona_path().write_text(
        "version: 1\nname: Maison\nlines:\n"
        "  vacuum_started: [\"{name} part nettoyer.\"]\n"
        "  vacuum_error: \"{name} est coince.\"\n",
        encoding="utf-8")
    voice = persona.load()
    assert voice.name == "Maison"
    assert persona.line(voice, "vacuum_started", name="Aspirateur") == "Aspirateur part nettoyer."
    assert persona.line(voice, "vacuum_error", name="Aspirateur") == "Aspirateur est coince."
    assert persona.line(voice, "vacuum_docked", name="Aspirateur") == \
        "Aspirateur is back on its dock."


def test_an_event_with_no_line_falls_back_or_stays_silent():
    voice = persona.Persona(name="Home", lines={"device_on": ["{name} on."]})
    assert persona.line(voice, "light_on", name="Desk") == "Desk on."
    assert persona.line(voice, "vacuum_started", name="Vac") == ""


def test_templates_tolerate_missing_placeholders():
    assert persona.render("{name} in {room}", name="Desk") == "Desk in "


def test_a_broken_persona_file_is_reported():
    from navig_home import paths

    paths.ensure_dir()
    paths.persona_path().write_text("lines: [not a mapping\n", encoding="utf-8")
    with pytest.raises(persona.PersonaError) as excinfo:
        persona.load()
    assert "not valid YAML" in str(excinfo.value)


def test_line_choice_is_deterministic_with_a_seeded_rng():
    voice = persona.Persona(name="Home", lines={"event": ["a {name}", "b {name}"]})
    first = persona.line(voice, "event", name="X", rng=random.Random(1))
    second = persona.line(voice, "event", name="X", rng=random.Random(1))
    assert first == second


# ── watch ────────────────────────────────────────────────────────────────


def _row(device_id="desk", kind="light", power="on", state=None, attributes=None,
         ok=True) -> dict:
    return {
        "device": device_id,
        "name": device_id.title(),
        "room": "office",
        "kind": kind,
        "provider": "ha",
        "ok": ok,
        "ready": True,
        "power": power,
        "state": {"state": state or power, "attributes": attributes or {}},
    }


def test_the_first_tick_is_a_silent_baseline():
    assert watch.transitions({}, {"desk": _row()}) == []


def test_a_power_change_becomes_the_kind_specific_event():
    events = watch.transitions({"desk": _row(power="off")}, {"desk": _row(power="on")})
    assert [event.event for event in events] == ["light_on"]
    assert events[0].name == "Desk"


def test_an_unreadable_device_becomes_offline_and_back_online():
    offline = _row(ok=False)
    events = watch.transitions({"desk": _row()}, {"desk": offline})
    assert [event.event for event in events] == ["device_offline"]
    back = watch.transitions({"desk": offline}, {"desk": _row()})
    assert [event.event for event in back] == ["device_online"]


def test_the_vacuum_starting_and_docking_are_meaningful():
    docked = _row("vac", "vacuum", power="on", state="docked")
    cleaning = _row("vac", "vacuum", power="on", state="cleaning")
    started = watch.transitions({"vac": docked}, {"vac": cleaning})
    assert [event.event for event in started] == ["vacuum_started"]
    finished = watch.transitions({"vac": cleaning}, {"vac": docked})
    assert [event.event for event in finished] == ["vacuum_docked"]


def test_a_vacuum_error_is_announced():
    cleaning = _row("vac", "vacuum", power="on", state="cleaning")
    error = _row("vac", "vacuum", power="on", state="error")
    events = watch.transitions({"vac": cleaning}, {"vac": error})
    assert "vacuum_error" in [event.event for event in events]


def test_a_battery_crossing_the_low_threshold_is_announced_once():
    high = _row("vac", "vacuum", power="on", state="cleaning", attributes={"battery": 40})
    low = _row("vac", "vacuum", power="on", state="cleaning", attributes={"battery": 18})
    events = watch.transitions({"vac": high}, {"vac": low})
    assert [event.event for event in events] == ["vacuum_battery_low"]
    assert events[0].value == 18


def test_climate_mode_and_target_changes_are_announced():
    before = _row("ac", "climate", power="on", attributes={
        "mode": "cool", "target_temp": 22.0, "current_temp": 24.0})
    after = _row("ac", "climate", power="on", attributes={
        "mode": "heat", "target_temp": 24.0, "current_temp": 22.5})
    events = {event.event for event in
              watch.transitions({"ac": before}, {"ac": after})}
    assert events == {"climate_mode", "climate_target", "temperature_changed"}


def test_small_temperature_and_humidity_drifts_are_ignored():
    before = _row("ac", "climate", attributes={"current_temp": 22.0, "mode": "cool"})
    after = _row("ac", "climate", attributes={"current_temp": 22.4, "mode": "cool"})
    assert watch.transitions({"ac": before}, {"ac": after}) == []
    humid_before = _row("hum", "humidifier", attributes={"humidity": 50})
    humid_after = _row("hum", "humidifier", attributes={"humidity": 52})
    assert watch.transitions({"hum": humid_before}, {"hum": humid_after}) == []


def test_one_loud_line_per_device_per_tick():
    cleaning = _row("vac", "vacuum", power="on", state="cleaning",
                    attributes={"battery": 40})
    error = _row("vac", "vacuum", power="on", state="error", attributes={"battery": 10})
    events = watch.transitions({"vac": cleaning}, {"vac": error})
    chosen = watch.meaningful(events)
    assert [event.event for event in chosen] == ["vacuum_error"]


def test_announce_renders_and_delivers_one_line():
    spoken: list[tuple[str, str]] = []
    events = [watch.Transition("vac", "Aspirateur", "living room", "vacuum", "vacuum_started")]
    announcements = watch.announce(
        events, devices=[], persona=persona.load(),
        speaker=lambda text, **kwargs: spoken.append((text, kwargs["room"]))
        or {"delivered": [{"channel": "ha-tts"}]})
    assert announcements[0].line.startswith("Aspirateur has started cleaning")
    assert spoken == [(announcements[0].line, "living room")]
    assert announcements[0].delivered == [{"channel": "ha-tts"}]


def test_announce_reports_a_failed_delivery_without_raising():
    def speaker(text, **kwargs):
        raise NotConfigured("no speakers", "set one up")

    events = [watch.Transition("vac", "Aspirateur", "", "vacuum", "vacuum_started")]
    announcements = watch.announce(events, devices=[], persona=persona.load(),
                                   speaker=speaker)
    assert announcements[0].error == "no speakers"


def test_a_dry_run_announces_nothing_out_loud():
    events = [watch.Transition("vac", "Aspirateur", "", "vacuum", "vacuum_started")]
    announcements = watch.announce(events, devices=[], persona=persona.load(), dry_run=True)
    assert announcements[0].delivered == [{"channel": "dry-run", "target": "all"}]


def test_watchable_excludes_kinds_without_a_changed_signal():
    devices = [_light(), Device(id="sensor", name="Sensor", kind="sensor", provider="manual")]
    assert [device.id for device in watch.watchable(devices)] == ["desk"]


def test_a_snapshot_renders_flat_json_rows():
    manual_light = Device(id="desk", name="Desk", room="office", kind="light",
                          provider="manual", capabilities=["power"])
    rows = watch.snapshot([manual_light])
    rendered = watch.render_snapshot(rows)
    assert rendered[0]["device"] == "desk"
    assert rendered[0]["reachable"] is True
    assert rendered[0]["power"] == "unknown"
