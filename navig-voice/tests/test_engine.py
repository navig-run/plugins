"""The dialog manager: routing, plan/commit, slot filling, memory and announcements."""

from __future__ import annotations

import pytest

from navig_voice import nlu
from navig_voice.profile import ProfileStore
from navig_voice.skills.base import SkillManifest


def test_power_turn_on_commits_and_reports( make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    reply = engine.ask("turn on the desk lamp")
    assert reply.ok is True
    assert reply.intent == "home.power"
    assert reply.skill == "home"
    assert "Desk lamp" in reply.speech
    assert reply.display_text == "Desk lamp: on"
    assert ("power", {"action": "on"}) in home.calls
    assert {"type": "highlight", "target": "desk-lamp"} in reply.directives


def test_power_turn_off_commits( make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    reply = engine.ask("turn the desk lamp off")
    assert reply.ok is True
    assert ("power", {"action": "off"}) in home.calls


def test_set_brightness_commits( make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    reply = engine.ask("set the desk lamp to 40 percent")
    assert reply.ok is True
    assert reply.intent == "home.set"
    assert ("set", {"assignment": "brightness=40"}) in home.calls


def test_vacuum_finds_the_inventory_vacuum( make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    reply = engine.ask("start the vacuum")
    assert reply.ok is True
    assert ("vacuum", {"action": "start"}) in home.calls


def test_climate_and_scene_commit( make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    assert engine.ask("set the clim temperature to 22").ok is True
    assert ("climate", {"action": "temp", "value": "22.0"}) in home.calls
    assert engine.ask("run the movie scene").ok is True
    assert ("scene", {"scene": "movie"}) in home.calls


def test_missing_home_plugin_is_honest( make_engine, fake_home):
    home = fake_home(available=False)
    engine = make_engine(home=home)
    reply = engine.ask("turn on the desk lamp")
    assert reply.ok is False
    assert "navig-home" in reply.speech
    assert not [call for call in home.calls if call[0] == "power"]


def test_failed_action_reports_the_reason( make_engine, fake_home):
    home = fake_home(failing=("power",))
    engine = make_engine(home=home)
    reply = engine.ask("turn on the desk lamp")
    assert reply.ok is False
    assert "power failed" in reply.speech
    assert reply.data["error"]


def test_batch_requires_confirmation_and_does_nothing( make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    reply = engine.ask("turn off everything")
    assert reply.ok is True
    assert reply.data["requires_confirmation"] is True
    assert reply.data["token"].startswith("plan-")
    assert not [call for call in home.calls if call[0] == "power"]
    assert "confirm" in reply.speech.lower()


def test_confirm_executes_the_batch_once( make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    reply = engine.ask("turn off everything")
    token = reply.data["token"]
    committed = engine.confirm(token)
    assert committed.ok is True
    assert committed.data["done"] == committed.data["total"] == 3
    power_calls = [call for call in home.calls if call[0] == "power"]
    assert len(power_calls) == 3
    replayed = engine.confirm(token)
    assert replayed.ok is True
    assert len([call for call in home.calls if call[0] == "power"]) == 3


def test_confirm_unknown_token_is_honest( make_engine):
    engine = make_engine()
    reply = engine.confirm("plan-missing")
    assert reply.ok is False
    assert "confirm" in reply.speech.lower() or "pending" in reply.speech.lower()


def test_force_plan_for_a_single_action( make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    reply = engine.ask("turn on the desk lamp", force_plan=True)
    assert reply.data["requires_confirmation"] is True
    assert not [call for call in home.calls if call[0] == "power"]
    assert engine.confirm(reply.data["token"]).ok is True
    assert ("power", {"action": "on"}) in home.calls


def test_plan_confirms_from_a_second_engine_instance(make_engine, fake_home, state_dir, config, clock):
    home = fake_home()
    first = make_engine(home=home)
    plan = first.ask("turn off everything").data["token"]
    second = make_engine(home=home)
    assert second.confirm(plan).ok is True


def test_unknown_intent_gets_helpful_examples( make_engine):
    engine = make_engine()
    reply = engine.ask("make me a sandwich")
    assert reply.intent == "unknown"
    assert reply.skill == "help"
    assert reply.data["matched"] is False
    assert reply.suggestions
    assert "turn on the desk lamp" in reply.speech


def test_missing_device_slot_is_requested_then_filled( make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    first = engine.ask("turn on")
    assert first.needs_slot == "device"
    assert engine.session.waiting is True
    second = engine.ask("the desk lamp")
    assert second.ok is True
    assert second.intent == "home.power"
    assert ("power", {"action": "on"}) in home.calls
    assert engine.session.waiting is False


def test_pronoun_resolves_to_the_last_device( make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    engine.ask("turn on the desk lamp")
    reply = engine.ask("turn it off")
    assert reply.ok is True
    assert ("power", {"action": "off"}) in home.calls
    assert "Desk lamp" in reply.speech


def test_status_reads_the_house( make_engine, fake_home):
    engine = make_engine(home=fake_home())
    reply = engine.ask("what's the status")
    assert reply.intent == "status"
    assert reply.ok is True
    assert "Home:" in reply.speech
    assert reply.display_text
    assert {"type": "open", "target": "home"} in reply.directives


def test_status_without_home_is_honest( make_engine, fake_home):
    engine = make_engine(home=fake_home(available=False))
    reply = engine.ask("status")
    assert reply.ok is False
    assert "navig-home" in reply.speech


def test_time_answers_in_the_asked_language( make_engine):
    engine = make_engine()
    english = engine.ask("what time is it")
    assert english.ok is True
    assert ":" in english.speech
    russian = engine.ask("который час")
    assert russian.language == "ru"
    assert "Сейчас" in russian.speech


def test_timers_through_the_engine( make_engine, clock):
    engine = make_engine()
    set_reply = engine.ask("set a timer for 5 minutes")
    assert set_reply.ok is True
    assert "5 minutes" in set_reply.speech
    listed = engine.ask("what timers are running")
    assert "5 minutes left" in listed.speech
    cancelled = engine.ask("cancel all timers")
    assert cancelled.ok is True
    assert "1 timer" in cancelled.speech


def test_alarms_through_the_engine( make_engine):
    engine = make_engine()
    set_reply = engine.ask("set an alarm for 7:30")
    assert set_reply.ok is True
    assert "7:30" in set_reply.speech
    listed = engine.ask("list my alarms")
    assert "7:30" in listed.speech
    assert engine.ask("cancel my alarms").ok is True


def test_due_announcements_speak_timers_and_alarms( make_engine, clock):
    engine = make_engine()
    engine.ask("set a timer for 1 minute")
    engine.ask("set an alarm for 7:30")
    clock.advance(61)
    announcement = engine.due_announcements()
    assert len(announcement) == 1
    assert "timer" in announcement[0].speech
    assert engine.due_announcements() == []


def test_persona_identity_and_personalised_greeting( make_engine):
    engine = make_engine()
    identity = engine.ask("who are you")
    assert "NAVIG" in identity.speech
    engine.ask("call me Alex")
    greeting = engine.ask("hello")
    assert "Alex" in greeting.speech
    assert ProfileStore().load().name == "Alex"


def test_french_and_russian_actions_reply_locally( make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    french = engine.ask("allume la lampe du bureau")
    assert french.language == "fr"
    assert french.ok is True
    assert "allume" in french.speech.lower()
    russian = engine.ask("выключи свет")
    assert russian.language == "ru"
    assert russian.ok is True


def test_skill_manifests_are_complete( make_engine):
    engine = make_engine()
    manifests = engine.skills()
    assert {manifest["name"] for manifest in manifests} == {
        "home", "timers", "alarms", "status", "time", "help", "persona",
        "notes", "pc", "media", "session", "chat",
    }
    for manifest in manifests:
        assert manifest["description"]
        assert manifest["acceptedIntents"]
        assert isinstance(manifest["slots"], list)
    home = next(manifest for manifest in manifests if manifest["name"] == "home")
    assert {"device", "value", "action"} <= {slot["name"] for slot in home["slots"]}


def test_manifest_without_description_is_rejected():
    from navig_voice.skills.base import VoiceSkill

    with pytest.raises(ValueError):
        SkillManifest(name="broken", description="  ", accepted_intents=()).as_dict()
    assert VoiceSkill is not None


def test_every_declared_intent_routes_to_a_skill( make_engine):
    engine = make_engine()
    for intent in nlu.INTENTS:
        assert engine.registry.for_intent(intent) is not None or intent == "unknown"


def test_empty_text_is_a_handled_miss( make_engine):
    engine = make_engine()
    reply = engine.ask("   ")
    assert reply.ok is False
    assert reply.speech


def test_plan_store_is_under_the_config_dir( make_engine, state_dir):
    from navig_voice import paths

    engine = make_engine()
    engine.ask("turn off everything")
    assert paths.plans_path().exists()
