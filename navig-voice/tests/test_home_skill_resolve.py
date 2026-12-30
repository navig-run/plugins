"""Typed slot resolution, batch scope, and the home skill's commit behaviour."""

from __future__ import annotations

from navig_voice.resolve import BATCH_WORDS, Resolver


def test_resolver_matches_exact_id(fake_home):
    home = fake_home()
    entity = Resolver(home).device("desk-lamp")
    assert entity.matched is True
    assert entity.id == "desk-lamp"
    assert entity.name == "Desk lamp"


def test_resolver_matches_name_case_insensitively(fake_home):
    entity = Resolver(fake_home()).device("desk LAMP")
    assert entity.matched is True
    assert entity.id == "desk-lamp"


def test_resolver_matches_a_unique_substring(fake_home):
    entity = Resolver(fake_home()).device("lamp")
    assert entity.matched is True
    assert entity.id == "desk-lamp"


def test_resolver_leaves_ambiguous_names_unresolved(fake_home):
    devices = [
        {"id": "lamp-a", "name": "Lamp A", "kind": "light", "capabilities": ["power"]},
        {"id": "lamp-b", "name": "Lamp B", "kind": "light", "capabilities": ["power"]},
    ]
    entity = Resolver(fake_home(devices=devices)).device("lamp")
    assert entity.matched is False
    assert entity.query == "lamp"


def test_resolver_matches_a_room(fake_home):
    entity = Resolver(fake_home()).room("office")
    assert entity.matched is True
    assert entity.id == "Office"


def test_resolver_without_a_home_backend(fake_home):
    resolver = Resolver(fake_home(available=False))
    assert resolver.inventory() == []
    assert resolver.device("desk lamp").matched is False


def test_resolver_batch_scope_words():
    resolver = Resolver(None)
    assert resolver.is_batch("everything") is True
    assert resolver.is_batch("the house") is True
    assert resolver.is_batch("tous") is True
    assert resolver.is_batch("все") is True
    assert resolver.is_batch("desk lamp") is False
    assert "everything" in BATCH_WORDS


def test_resolver_power_devices(fake_home):
    entities = Resolver(fake_home()).power_devices()
    assert {entity.id for entity in entities} == {"desk-lamp", "office-light", "clim"}


def test_batch_resolution_lists_power_devices(fake_home):
    from navig_voice import nlu

    resolution = Resolver(fake_home()).resolve(nlu.parse("turn off everything"))
    assert resolution.batch is True
    assert len(resolution.devices) == 3
    assert resolution.as_dict()["batch"] is True


def test_colour_and_temperature_assignments(make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    assert engine.ask("set the desk lamp colour to #ff8800").ok is True
    assert ("set", {"assignment": "color=#ff8800"}) in home.calls
    assert engine.ask("set the desk lamp temperature to 2700").ok is True
    assert ("set", {"assignment": "temp=2700"}) in home.calls


def test_vacuum_actions(make_engine, fake_home):
    home = fake_home()
    engine = make_engine(home=home)
    assert engine.ask("send the vacuum home").ok is True
    assert ("vacuum", {"action": "dock"}) in home.calls


def test_vacuum_without_one_in_the_inventory_is_honest(make_engine, fake_home):
    engine = make_engine(home=fake_home(devices=[]))
    reply = engine.ask("start the vacuum")
    assert reply.ok is False
    assert "vacuum" in reply.speech.lower()


def test_scene_failure_is_reported(make_engine, fake_home):
    engine = make_engine(home=fake_home(failing=("scene",)))
    reply = engine.ask("run the movie scene")
    assert reply.ok is False
    assert "scene" in reply.speech.lower()


def test_batch_with_one_failure_is_partial_and_honest(make_engine, fake_home):
    home = fake_home(failing_devices=("office-light",))
    engine = make_engine(home=home)
    token = engine.ask("turn off everything").data["token"]
    reply = engine.confirm(token)
    assert reply.ok is False
    assert reply.data["done"] == 2
    assert reply.data["total"] == 3
    assert len(reply.data["failures"]) == 1
    assert "2 of 3" in reply.speech
    assert "failed" in reply.speech


def test_batch_with_nothing_switchable_is_refused(make_engine, fake_home):
    devices = [{"id": "vac", "name": "Vac", "kind": "vacuum", "capabilities": ["vacuum"]}]
    engine = make_engine(home=fake_home(devices=devices))
    reply = engine.ask("turn off everything")
    assert reply.ok is False
    assert "switch" in reply.speech.lower() or "nothing" in reply.speech.lower()


def test_unresolved_device_keeps_the_spoken_query(make_engine, fake_home):
    engine = make_engine(home=fake_home(devices=[]))
    reply = engine.ask("turn on the kitchen light")
    assert reply.ok is True
    assert reply.data["device_query"] == "kitchen light"
    assert reply.data["device"]["matched"] is False


def test_three_channel_reply_for_an_action(make_engine, fake_home):
    engine = make_engine(home=fake_home())
    reply = engine.ask("set the desk lamp to 40 percent")
    assert reply.speech != reply.display_text
    assert "brightness" in reply.display_text
    assert reply.directives
    assert reply.written() == reply.display_text
    payload = reply.as_dict()
    assert set(payload) >= {"speech", "display_text", "directives", "intent", "skill"}


def test_room_slot_is_resolved_in_the_context(make_engine, fake_home):
    controller = fake_home()
    engine = make_engine(home=controller)
    reply = engine.ask("turn on the desk lamp")
    assert reply.data["device"]["room"] == "Office"
