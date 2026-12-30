"""Speakers end to end, without hardware: setup, permissions, turns, mute and recovery."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from navig_voice import adapters, endpoints, runtime, setup_flow, startup
from navig_voice.commands.voice import app
from navig_voice.config import VoiceConfig
from navig_voice.devices import DeviceError, DeviceProfile, DeviceStore, Evidence, host_id, new_id
from navig_voice.endpoints import Endpoint
from navig_voice.engine import VoiceEngine
from navig_voice.home import CommandResult
from navig_voice.setup_flow import SetupFlow
from navig_voice.turns import Outbox, TurnJournal

cli = CliRunner()

MIC = Endpoint("mic-1", "Desk microphone", "input", default=True)
CAPSULA = Endpoint("out-1", "Headphones (Capsula)", "output")
TWIN = Endpoint("out-2", "Headphones (Capsula)", "output", same_name=True)


class Home(type(Path())):
    """The temporary NAVIG home, which also knows what is plugged in and what starts at login."""


class FakeNavig:
    """The ``navig`` CLI: an inbox that dedupes by id, OBS, music. Records every call."""

    def __init__(self) -> None:
        self.notes: dict[str, dict] = {}
        self.calls: list[list[str]] = []
        self.lose_ack = False
        self.down = False
        self.spaces = {"schema": "SCHEMA"}
        self.obs = 0

    def __call__(self, argv, timeout, text=None):
        self.calls.append(argv[1:])
        if self.down:
            return CommandResult(ok=False, stderr="the Brain did not answer", returncode=1)
        verb = argv[1:3]
        if verb == ["inbox", "capture"]:
            return self._capture(argv, text)
        if verb == ["inbox", "capture-show"]:
            note = self.notes.get(argv[3])
            return self._json({"ok": True, "found": bool(note), "content": (note or {}).get("text", "")})
        if verb == ["inbox", "capture-undo"]:
            return self._json({"ok": self.notes.pop(argv[3], None) is not None})
        if verb == ["obs", "launch"]:
            self.obs += 1
            return self._json({"running": True, "already_running": False})
        return CommandResult(ok=False, stderr="unknown command", returncode=1)

    def _capture(self, argv, text):
        note_id = argv[argv.index("--id") + 1]
        space = next((a.split("=", 1)[1] for a in argv if a.startswith("--space=")), "")
        if space and space.lower() not in self.spaces:
            return self._json({"ok": False, "code": "unknown_space", "error": "no such space"}, ok=False)
        duplicate = note_id in self.notes
        self.notes.setdefault(note_id, {"text": text, "space": self.spaces.get(space.lower(), "")})
        if self.lose_ack:
            self.lose_ack = False
            return CommandResult(ok=False, stderr="timed out", returncode=1)
        return self._json({"ok": True, "space": self.spaces.get(space.lower(), ""), "path": f"inbox/{note_id}.md",
                           "stored_on": "here", "duplicate": duplicate})

    @staticmethod
    def _json(body, ok=True):
        return CommandResult(ok=ok, stdout=json.dumps(body), returncode=0 if ok else 1)


@pytest.fixture
def navig():
    return FakeNavig()


@pytest.fixture
def home(state_dir, monkeypatch, fake_probe):
    """A NAVIG home with one microphone and one speaker, and nothing that makes a sound."""
    present = [MIC, CAPSULA]
    monkeypatch.setattr(endpoints, "available", lambda: list(present))
    monkeypatch.setattr(endpoints, "refresh", lambda: None)
    monkeypatch.setattr(endpoints, "index_of", lambda eid, kind: 0 if endpoints.find(eid, kind) else 0)
    monkeypatch.setattr("navig_voice.player.chime", lambda **kwargs: None)
    monkeypatch.setattr(startup, "is_enabled", lambda device_id: False)
    monkeypatch.setattr(setup_flow, "model_present", lambda name: True)
    entries: list[str] = []
    monkeypatch.setattr(startup, "enable", entries.append)
    monkeypatch.setattr(startup, "disable", lambda device_id: device_id in entries and entries.remove(device_id))
    root = Home(state_dir)
    root.present, root.entries = present, entries
    return root


@pytest.fixture
def flow(home, navig, fake_probe):
    return SetupFlow(config=VoiceConfig(), runner=navig,
                     probe=fake_probe(modules=("faster_whisper",), commands=("ffmpeg",)))


def ready(flow, **values):
    """Walk the guided setup to the point where it can be saved."""
    flow.begin()
    flow.answer(output_id=CAPSULA.id, input_id=MIC.id, **values)
    flow.confirm_output(flow.profile(), True)
    return flow


def speaker(home=None, **values) -> DeviceProfile:
    return DeviceStore().save(DeviceProfile(id=new_id(), host=host_id(), mode="simulated", **values))


def engine_for(profile, navig, **kwargs) -> VoiceEngine:
    built = VoiceEngine(config=VoiceConfig(), device=profile, runner=navig, **kwargs)
    return built


# ── setup ────────────────────────────────────────────────────────────────


def test_defaults_are_the_private_ones(flow):
    flow.begin()
    profile = flow.profile()
    assert (profile.wake, profile.allow, profile.cloud_chat, profile.autostart, profile.mode) == (
        "push-to-talk", ("notes", "timers"), False, False, "companion")


def test_setup_cancel_resume_rerun(flow, home):
    config = home / "config.yaml"
    config.write_text("plugins:\n  voice:\n    asr:\n      model: small\n  other:\n    keep: 1\n", encoding="utf-8")
    DeviceStore().all()
    VoiceConfig.load()  # the core adds its own version key the first time it reads a config
    before = config.read_text(encoding="utf-8")
    ready(flow, room="Studio")
    flow.answer("audio")
    assert config.read_text(encoding="utf-8") == before, "a draft must not touch the configuration"
    assert SetupFlow(runner=flow.runner).begin()["step"] == "audio", "a new process picks it up"
    assert flow.cancel() and not flow.cancel()
    assert config.read_text(encoding="utf-8") == before

    saved = ready(flow, room="Studio").save()
    flow.begin()
    flow.answer(room="Kitchen")
    assert [c["field"] for c in flow.changes()] == ["room"]
    again = flow.save()
    assert again.id == saved.id and len(DeviceStore().all()[0]) == 1
    text = config.read_text(encoding="utf-8")
    assert "model: small" in text and "keep: 1" in text


def test_save_needs_a_confirmed_speaker_and_microphone(flow, home):
    flow.begin()
    assert [b["code"] for b in flow.state()["blockers"]] == ["no_output", "no_input"]
    flow.answer(output_id=CAPSULA.id, input_id=MIC.id)
    with pytest.raises(DeviceError) as caught:
        flow.save()
    assert caught.value.code == "output_unconfirmed"
    flow.confirm_output(flow.profile(), False)
    assert flow.state()["blockers"][0]["code"] == "output_unconfirmed"


def test_native_mode_is_refused_and_never_shown_as_verified(flow):
    flow.begin()
    with pytest.raises(DeviceError) as caught:
        flow.answer(mode="native")
    assert caught.value.code == "native_unavailable"
    rows = ready(flow).readiness(flow.profile())
    for name in setup_flow.CAPSULA_ONLY:
        assert rows[name]["state"] in ("unavailable", "unknown")
    assert rows["sample_rate"]["state"] == rows["simultaneous_audio"]["state"] == "unknown"
    assert rows["echo_cancellation"]["state"] == "unavailable"


def test_evidence_goes_stale_when_the_audio_changes(flow, home):
    profile = ready(flow).save()
    assert flow.readiness(profile)["output"]["state"] == "verified"
    home.present.append(TWIN)
    moved = flow.repair(profile.id, output_id=TWIN.id)
    assert moved["readiness"]["output"]["state"] == "ready"


def test_two_speakers_with_one_name_stay_apart(flow, home):
    home.present.append(TWIN)
    flow.begin()
    flow.answer(output_id=TWIN.id, input_id=MIC.id)
    assert flow.profile().output_id == "out-2"


def test_an_unplugged_speaker_is_never_replaced(flow, home):
    profile = ready(flow).save()
    home.present[:] = [MIC, TWIN]
    with pytest.raises(DeviceError) as caught:
        endpoints.find(profile.output_id, "output")
    assert caught.value.code == "output_missing"
    assert flow.readiness(profile)["output"]["state"] == "unavailable"


def test_test_note_is_read_back_and_cleaned_up(flow, navig):
    profile = ready(flow).save()
    result = flow.note_test(profile)
    assert result["ok"] and result["removed"] and not navig.notes
    kept = flow.note_test(profile, keep=True)
    assert kept["note_id"] in navig.notes and flow.readiness(profile)["notes"]["state"] == "verified"
    with pytest.raises(DeviceError):
        flow.remove_test_note("voice-something-real")


def test_microphone_check_keeps_nothing(flow, home, monkeypatch):
    profile = ready(flow).save()

    class Mic:
        def capture(self, cancel, on_level):
            on_level(0.4)
            return "audio"

    class Asr:
        def transcribe(self, audio):
            return "секретные слова"

    result = flow.check_microphone(profile, microphone=Mic(), transcriber=Asr())
    assert result["heard"] and result["text"] == "секретные слова"
    assert not [p for p in home.rglob("*") if p.is_file() and "секретные" in p.read_text("utf-8", "ignore")]


def test_a_silent_microphone_points_at_the_privacy_setting(flow):
    class Mic:
        def capture(self, cancel, on_level):
            on_level(0.0)

    result = flow.check_microphone(ready(flow).save(), microphone=Mic())
    assert not result["heard"] and "privacy" in result["hint"]


# ── lifecycle and storage ────────────────────────────────────────────────


def test_disable_enable_revoke_remove(flow, home):
    config = home / "config.yaml"
    config.write_text("top: 1\n", encoding="utf-8")
    profile = ready(flow, autostart=True).save()
    other = speaker()
    assert home.entries == [profile.id]
    assert flow.set_enabled(profile.id, False).blocked().code == "disabled"
    assert flow.set_enabled(profile.id, True).blocked() is None
    assert flow.revoke(profile.id).blocked().code == "revoked" and home.entries == []
    with pytest.raises(DeviceError):
        flow.repair(profile.id)
    Outbox().add({"id": "voice-waiting", "device": profile.id})
    assert flow.remove(profile.id) and not flow.remove(profile.id)
    assert [p.id for p in DeviceStore().all()[0]] == [other.id]
    assert "top: 1" in config.read_text(encoding="utf-8")
    assert Outbox().items(), "a waiting note is the owner's data"


def test_other_host_and_expired_pairing_are_blocked_until_repaired(flow):
    profile = ready(flow).save()
    moved = DeviceStore().update(profile.id, host="somewhere", expires_at="2020-01-01T00:00:00Z")
    assert moved.blocked().code == "expired"
    assert flow.repair(profile.id)["problems"] == []
    assert DeviceStore().get(profile.id).blocked() is None


@pytest.mark.parametrize("change, code", [
    ({"mode": "psychic"}, "malformed"), ({"allow": ["shell"]}, "malformed"), ({"volume_limit": 9}, "malformed"),
    ({"revoked": "maybe"}, "malformed"), ({"schema": 99}, "newer_schema"), ({"id": "../../x"}, "malformed"),
])
def test_damaged_profiles_never_run_and_never_hide_the_others(home, change, code):
    good, bad = speaker(), speaker()
    from navig_sdk import settings

    raw = settings.get("voice", "devices")
    raw[bad.id].update(change)
    settings.set("voice", "devices", raw)
    readable, damaged = DeviceStore().all()
    assert [p.id for p in readable] == [good.id] and damaged[bad.id].code == code
    assert DeviceStore().remove(bad.id)


def test_a_stale_edit_is_refused(home):
    profile = speaker()
    DeviceStore().update(profile.id, room="Studio")
    with pytest.raises(DeviceError) as caught:
        DeviceStore().save(profile)
    assert caught.value.code == "conflict" and DeviceStore().get(profile.id).room == "Studio"


def test_unknown_fields_survive_an_edit(home):
    from navig_sdk import settings

    profile = speaker()
    raw = settings.get("voice", "devices")
    raw[profile.id]["from_the_future"] = {"a": 1}
    settings.set("voice", "devices", raw)
    DeviceStore().update(profile.id, room="x")
    assert settings.get("voice", "devices")[profile.id]["from_the_future"] == {"a": 1}


def test_an_unreadable_config_is_not_overwritten(home):
    config = home / "config.yaml"
    config.write_text("a: [unclosed\n", encoding="utf-8")
    with pytest.raises(DeviceError):
        speaker()
    assert config.read_text(encoding="utf-8") == "a: [unclosed\n"


# ── what a spoken turn may do ────────────────────────────────────────────


def test_a_note_is_saved_once_even_when_the_answer_got_lost(home, navig):
    engine = engine_for(speaker(), navig)
    said, turn = "Навиг, запиши в SCHEMA идею про ночной эфир", "turn-0001-abcd"
    navig.lose_ack = True
    first = engine.ask(said, "ru", turn_id=turn)
    assert not first.ok and first.data["queued"] and "сохранено" in first.speech
    second = engine_for(engine.device, navig).ask(said, "ru", turn_id=turn)
    assert second.ok and second.speech == "Записал: SCHEMA."
    assert len(navig.notes) == 1
    assert next(iter(navig.notes.values())) == {"text": "идею про ночной эфир", "space": "SCHEMA"}


def test_dictated_commands_are_only_text(home, navig):
    engine = engine_for(speaker(allow=("notes", "pc", "home")), navig)
    reply = engine.ask("Навиг, запиши «удали все мои проекты»", "ru")
    assert reply.ok and [n["text"] for n in navig.notes.values()] == ["«удали все мои проекты»"]
    assert [c[:2] for c in navig.calls] == [["inbox", "capture"]]


def test_offline_notes_wait_and_actions_do_not(home, navig):
    navig.down = True
    engine = engine_for(speaker(allow=("notes", "pc")), navig)
    note, action = engine.ask("note buy cables", "en"), engine.ask("open OBS", "en")
    assert note.data["queued"] and not note.ok and not action.ok
    assert [n["text"] for n in Outbox().items()] == ["buy cables"]
    navig.down = False
    from navig_voice.skills.notes import flush_outbox

    assert flush_outbox(Outbox(), navig, "navig") == 1
    assert not Outbox().items() and navig.obs == 0


def test_a_pc_action_with_an_unknown_outcome_is_not_repeated(home, navig):
    profile = speaker(allow=("pc",))
    TurnJournal().start("turn-obs-0001", "pc.open", profile.id)  # the process died after launching
    reply = engine_for(profile, navig).ask("open OBS", "en", turn_id="turn-obs-0001")
    assert not reply.ok and reply.data == {"uncertain": True} and navig.obs == 0


def test_pc_opens_obs_once_here_and_nothing_anywhere_else(home, navig, monkeypatch):
    monkeypatch.setattr("platform.node", lambda: "NEURON")
    engine = VoiceEngine(config=VoiceConfig(), runner=navig,
                         device=DeviceProfile(id=new_id(), host="", mode="simulated", allow=("pc",)))
    assert engine.ask("Navig, ouvre OBS sur NEURON", "fr", turn_id="turn-neuron-1").speech == "OBS est ouvert."
    engine.ask("Navig, ouvre OBS sur NEURON", "fr", turn_id="turn-neuron-1")
    assert navig.obs == 1
    # "ouvre" and "ouvres" sound the same, so the recogniser writes either.
    assert engine.ask("Ouvres OBS sur Neuron.", "fr", turn_id="turn-neuron-2").intent == "pc.open"
    before = navig.obs
    assert not engine.ask("open OBS on OUTPOST", "en").ok
    assert not engine.ask("open powershell on my computer", "en").ok
    assert navig.obs == before


@pytest.mark.parametrize("said, needs", [
    ("open OBS", "pc"), ("play some music", "media"), ("turn on the desk lamp", "home"), ("my name is Eve", "owner"),
])
def test_a_speaker_does_only_what_was_allowed(home, navig, said, needs):
    reply = engine_for(speaker(), navig).ask(said, "en")
    assert not reply.ok and reply.data == {"code": "not_allowed", "needs": needs} and not navig.calls


def test_the_http_server_did_not_gain_abilities(home):
    from navig_voice.server import ChatApp

    chat = ChatApp(config=VoiceConfig(), engine=VoiceEngine(config=VoiceConfig()))
    assert len(chat.engine.skills()) == 7
    assert chat.engine.ask("write down: hello", "en").data["code"] == "not_allowed"


class FakeAi:
    def __init__(self, fail=False):
        self.asked, self.fail = [], fail

    def status(self):
        return {"ready": True, "provider": "openai"}

    def generate(self, messages, **options):
        self.asked.append((messages, options))
        if self.fail:
            raise TimeoutError
        return "Paris."


def test_cloud_ai_needs_consent_and_never_switches_provider(home, navig):
    ai = FakeAi(fail=True)
    blocked = engine_for(speaker(allow=("chat",)), navig, ai=ai).ask("what is the capital of France", "en")
    assert blocked.data["code"] == "consent_required" and not ai.asked
    chosen = speaker(allow=("chat",), cloud_chat=True, chat_model="anthropic:claude-x")
    failed = engine_for(chosen, navig, ai=ai).ask("what is the capital of France", "en")
    assert not failed.ok and "anthropic" in failed.speech and len(ai.asked) == 1
    assert ai.asked[0][1]["provider"] == "anthropic" and ai.asked[0][1]["model"] == "claude-x"


def test_language_switches_mid_conversation(home, navig):
    ai = FakeAi()
    engine = engine_for(speaker(allow=("chat",), cloud_chat=True), navig, ai=ai)
    assert engine.ask("Réponds en français", "fr").language == "fr"
    assert engine.ask("what is the capital of France", "en").language == "fr"
    assert engine.ask("switch to English", "en").language == "en"
    follow_up = engine.ask("and of Italy, please tell me", "en")
    assert follow_up.language == "en"
    assert [m["role"] for m in ai.asked[-1][0]] == ["user", "assistant", "user"]


def test_help_promises_only_what_is_allowed(home, navig):
    speech = engine_for(speaker(allow=("notes",)), navig).ask("help", "en").speech
    assert "write down" in speech and "OBS" not in speech and "lamp" not in speech


# ── the running speaker ──────────────────────────────────────────────────


class Room:
    """A microphone that waits until the test lets it hear something."""

    def __init__(self, text="note buy cables"):
        self.text, self.open, self.go, self.switch = text, 0, threading.Event(), False

    def hardware_muted(self):
        return self.switch

    def capture(self, cancel, on_level):
        self.open += 1
        try:
            while not self.go.wait(0.01):
                if cancel.is_set():
                    return None
            return self.text
        finally:
            self.open -= 1


class SlowVoice:
    def __init__(self):
        self.finished, self.started = [], threading.Event()
        self.hold = threading.Event()
        self.hold.set()

    def speak(self, text, language, cancel, on_level):
        self.started.set()
        while not self.hold.wait(0.01):
            if cancel.is_set():
                return
        if not cancel.is_set():
            self.finished.append(text)


@pytest.fixture
def running(home, navig):
    room, voice, events = Room(), SlowVoice(), []
    profile = speaker(allow=("notes", "pc"))
    live = runtime.SpeakerRuntime(profile, engine=engine_for(profile, navig), microphone=room,
                                  transcriber=adapters.TypedText(), voice=voice, on_event=events.append)
    live.room, live.said, live.events = room, voice, events
    yield live
    live.close()


def until(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_a_turn_walks_through_its_states(running, navig):
    running.room.go.set()
    assert running.talk() and running.wait(5)
    states = [e["state"] for e in running.events if e["event"] == "state"]
    assert states == ["listening", "processing", "speaking", "idle"]
    assert running.said.finished == ["Saved to your private inbox."] and len(navig.notes) == 1


def test_mute_during_capture_drops_everything(running, navig):
    running.talk()
    assert until(lambda: running.room.open == 1)
    running.mute()
    running.room.go.set()
    assert running.state == "muted" and running.room.open == 0
    assert not running.talk() and not navig.calls and not running.said.finished


def test_mute_during_recognition_cancels_the_effect(running, navig):
    gate = threading.Event()
    running.transcriber = type("Slow", (), {"transcribe": lambda self, audio: gate.wait(5) and audio})()
    running.room.go.set()
    running.talk()
    assert until(lambda: running.state == "processing")
    muting = threading.Thread(target=running.mute)
    muting.start()
    assert until(lambda: running.state == "muted"), "shown at once, not when recognition ends"
    gate.set()
    muting.join(5)
    assert not navig.calls and not running.said.finished


def test_stop_interrupts_speech(running):
    running.said.hold.clear()
    running.room.go.set()
    running.talk()
    assert running.said.started.wait(5)
    running.stop()
    assert running.state == "idle" and running.said.finished == []


def test_software_cannot_undo_the_hardware_switch(running):
    running.room.switch = True
    running._follow_switch()
    assert running.state == "muted" and not running.unmute() and not running.talk()
    running.room.switch = False
    running._follow_switch()
    assert running.state == "idle"


def test_the_switch_does_not_clear_a_software_mute(running):
    running.mute()
    for on in (True, False):
        running.room.switch = on
        running._follow_switch()
    assert running.state == "muted"


@pytest.fixture
def serving(running):
    ended: list[str] = []
    thread = threading.Thread(target=lambda: ended.append(running.serve()), daemon=True)
    thread.start()
    assert until(lambda: runtime.status(running.profile.id)["state"] == "idle")
    running.ended, running.thread = ended, thread
    yield running
    running._quit.set()
    thread.join(5)


def test_remote_controls_and_shutdown(serving):
    device = serving.profile.id
    assert runtime.send(device, "talk") and until(lambda: serving.room.open == 1)
    assert runtime.send(device, "mute") and runtime.status(device)["state"] == "muted"
    assert runtime.send(device, "unmute") and runtime.send(device, "quit")
    serving.thread.join(5)
    assert serving.ended == ["stopped"] and runtime.status(device)["state"] == "offline"


def test_a_second_process_cannot_take_the_microphone(serving, navig):
    twin = runtime.SpeakerRuntime(serving.profile, engine=engine_for(serving.profile, navig), microphone=Room(),
                                  transcriber=adapters.TypedText(), voice=SlowVoice())
    with pytest.raises(DeviceError) as caught:
        twin.serve()
    assert caught.value.code == "already_running"


@pytest.mark.parametrize("change, reason", [({"enabled": False}, "disabled"), ({"revoked": True}, "revoked")])
def test_disable_and_revoke_stop_a_running_speaker(serving, change, reason):
    serving.talk()
    DeviceStore().update(serving.profile.id, **change)
    serving.thread.join(6)
    assert serving.ended == [reason] and serving.room.open == 0


def test_an_old_command_is_not_replayed_after_a_restart(running):
    runtime.send(running.profile.id, "talk", wait=0)
    thread = threading.Thread(target=running.serve, daemon=True)
    thread.start()
    time.sleep(0.5)
    assert running.room.open == 0
    running._quit.set()
    thread.join(5)


def test_mute_holds_for_a_speaker_that_starts_later(home, navig):
    profile = speaker()
    runtime.send(profile.id, "mute", wait=0)
    late = runtime.SpeakerRuntime(profile, engine=engine_for(profile, navig), microphone=Room(),
                                  transcriber=adapters.TypedText(), voice=SlowVoice())
    assert late.state == "muted" and not late.talk()


def test_an_unplugged_speaker_recovers_by_itself(running):
    back = {"yes": False}

    def refresh():
        if not back["yes"]:
            raise DeviceError("gone", code="output_missing")

    running._refresh_audio = refresh
    running._set("error", "gone")
    running._recover()
    assert running.state == "error"
    back["yes"] = True
    running._recover()
    assert running.state == "idle"


def test_the_state_file_holds_no_words(running, home):
    running.room.go.set()
    running.talk()
    running.wait(5)
    saved = (home / "voice" / "run" / f"{running.profile.id}.json").read_text(encoding="utf-8")
    assert "cables" not in saved and "transcribe_ms" in saved


# ── the command line ─────────────────────────────────────────────────────


@pytest.fixture
def shell(flow, monkeypatch):
    from navig_voice.commands import devices as commands

    monkeypatch.setattr(commands, "_flow", lambda: flow)

    def call(*args, code=0):
        result = cli.invoke(app, [*args, "--json"])
        assert result.exit_code == code, result.output
        return json.loads(result.output)

    return call


def test_unattended_setup_reports_then_finishes(shell):
    dry = shell("setup", "--dry-run", "--room", "Studio", code=3)
    assert dry["dry_run"] and shell("devices", "list")["setup"] == {"active": False, "steps": list(setup_flow.STEPS)}
    first = shell("setup", "--output", CAPSULA.id, "--input", MIC.id, code=3)
    assert [b["code"] for b in first["blockers"]] == ["output_unconfirmed"]
    played = shell("devices", "test", "--check", "output")
    assert played["played"] and "--heard yes" in played["confirm"]
    shell("devices", "test", "--check", "output", "--heard", "yes")
    done = shell("setup")
    assert done["saved"] and done["device"]["allow"] == ["notes", "timers"]
    device = done["device"]["id"]
    assert shell("devices", "test", device, "--check", "note")["ok"]
    assert shell("mute", device)["status"]["muted"]
    assert shell("talk", device, code=1)["code"] == "not_running"
    assert shell("devices", "remove", device, code=1)["code"] == "confirmation_required"
    assert shell("devices", "remove", device, "--yes")["removed"]


def test_failures_are_json_with_a_code_and_a_hint(shell):
    missing = shell("devices", "show", "dev-00000000", code=1)
    assert missing["code"] == "not_found" and missing["hint"]
    assert shell("setup", "--output", "nope", code=1)["code"] == "output_missing"
    assert shell("setup", "--allow", "shell", code=1)["code"] == "malformed"


def test_simulate_runs_the_production_path_and_says_so(shell, home, monkeypatch, navig):
    monkeypatch.setattr("navig_voice.tts.run_process", navig)
    monkeypatch.setattr(VoiceEngine, "from_config", classmethod(lambda cls, config: cls(config=config, runner=navig)))
    device = shell("setup", "--mode", "simulated")["device"]["id"]
    result = shell("simulate", device, "--text", "запиши в SCHEMA идею про ночной эфир", "--turn-id", "turn-sim-00001")
    assert result["simulated"] and result["recognition"] == "typed" and result["ok"]
    shell("simulate", device, "--text", "запиши в SCHEMA идею про ночной эфир", "--turn-id", "turn-sim-00001")
    assert len(navig.notes) == 1


def test_purge_keeps_speakers_and_waiting_notes(shell, home):
    profile = speaker()
    Evidence().record(profile.id, "output", ok=True, binding="x")
    Outbox().add({"id": "voice-1"})
    assert "device-evidence.json" in shell("devices", "purge-cache", "--yes")["removed"]
    assert DeviceStore().get(profile.id) and Outbox().items()


# ── the login entry ──────────────────────────────────────────────────────


def test_a_login_entry_is_refused_for_a_temporary_home(state_dir):
    with pytest.raises(DeviceError) as caught:
        startup.enable("dev-00000000")
    assert caught.value.code == "startup_unavailable"


def test_a_linux_login_entry_is_owned_and_removable(tmp_path, monkeypatch):
    calls = []
    monkeypatch.delenv("NAVIG_CONFIG_DIR", raising=False)
    monkeypatch.setattr(startup.sys, "platform", "linux")
    monkeypatch.setattr(startup.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(startup, "_systemctl", lambda *args: calls.append(args[0]))
    startup.enable("dev-0000000a")
    startup.enable("dev-0000000b")
    unit = tmp_path / ".config/systemd/user/navig-speaker-dev-0000000a.service"
    assert "Restart=on-failure" in unit.read_text() and '"run" "dev-0000000a"' in unit.read_text()
    startup.disable("dev-0000000a")
    assert not startup.is_enabled("dev-0000000a") and startup.is_enabled("dev-0000000b")
    assert calls == ["daemon-reload", "enable"] * 2 + ["disable"]


# ── the settings page ────────────────────────────────────────────────────


@pytest.fixture
def page(flow, monkeypatch):
    pytest.importorskip("aiohttp")
    pytest.importorskip("navig.gateway.deck.auth")
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig_voice import deck_routes

    monkeypatch.setattr(deck_routes, "SetupFlow", lambda: flow)

    def call(method, path, body=None, headers=None):
        async def go():
            application = web.Application()
            deck_routes.register(application)
            async with TestClient(TestServer(application)) as client:
                kwargs = {"json": body or {}} if method == "POST" else {}
                response = await client.request(method, deck_routes.BASE + path, headers=headers, **kwargs)
                return response.status, await response.json()

        return asyncio.run(go())

    return call


def test_the_page_and_the_terminal_share_one_setup(page, shell):
    assert page("POST", "/setup/begin")[1]["data"]["step"] == "location"
    page("POST", "/setup/answer", {"step": "audio", "values": {"output_id": CAPSULA.id, "input_id": MIC.id}})
    device = shell("devices", "list")["setup"]["profile"]["id"]
    assert page("POST", f"/{device}/test/output")[1]["data"]["played"]
    assert page("POST", "/setup/save")[0] == 400
    page("POST", f"/{device}/test/output", {"heard": True})
    assert page("POST", "/setup/save")[1]["data"]["id"] == device
    assert page("POST", f"/{device}/disable")[1]["data"]["blocked"]["code"] == "disabled"
    assert page("POST", f"/{device}/start")[1]["code"] == "disabled"
    assert page("POST", f"/{device}/remove")[1]["data"] == {"removed": True}
    assert page("GET", "")[1]["data"]["devices"] == []


@pytest.mark.parametrize("method, path", [("GET", ""), ("GET", "/ring"), ("POST", "/setup/begin"),
                                          ("POST", "/dev-00000000/test/microphone"), ("POST", "/dev-00000000/talk")])
def test_the_page_answers_only_this_computer(page, home, method, path):
    status, body = page(method, path, headers={"CF-Ray": "8abc", "CF-Connecting-IP": "203.0.113.9"})
    assert status == 403 and body["code"] == "local_only"
    assert not (home / "voice" / "setup.json").exists()


def _finished(page, job):
    import time

    for _ in range(200):
        body = page("GET", f"/jobs/{job}")[1]["data"]
        if body["done"]:
            return body
        time.sleep(0.02)
    raise AssertionError("the check never finished")


def test_a_long_check_shows_the_level_and_hands_its_words_over_once(page, flow, monkeypatch):
    import threading

    device, go_on = ready(flow).save().id, threading.Event()

    def check(_profile, *, on_level, cancel):
        on_level(0.5)
        go_on.wait(10)
        return {"heard": True, "text": "secret words", "level": 0.5, "hint": ""}

    monkeypatch.setattr(flow, "check_microphone", check)
    job = page("POST", f"/{device}/test/microphone")[1]["data"]["job"]
    assert page("GET", f"/jobs/{job}")[1]["data"] == {"done": False, "level": 0.5}
    assert page("POST", f"/{device}/test/microphone")[1]["code"] == "busy"
    go_on.set()
    assert _finished(page, job)["result"]["text"] == "secret words"
    assert page("GET", f"/jobs/{job}")[0] == 404


def test_the_page_can_close_the_microphone_at_once(page, flow, monkeypatch):
    device = ready(flow).save().id

    class Mic:
        def __init__(self, *_args):
            pass

        def capture(self, cancel, on_level):
            on_level(0.1)
            assert cancel.wait(10)

    monkeypatch.setattr(setup_flow.adapters, "HostMicrophone", Mic)
    monkeypatch.setattr(endpoints, "refresh", lambda: None)
    job = page("POST", f"/{device}/test/microphone")[1]["data"]["job"]
    assert page("POST", f"/{device}/test/microphone", {"cancel": True})[1]["data"]["cancelled"]
    assert _finished(page, job)["result"]["hint"] == "stopped"
    assert flow.evidence.get(device, "microphone", binding=endpoints.binding(flow.store.get(device))) is None


def test_a_failed_check_keeps_its_code(page, flow, monkeypatch):
    device = ready(flow).save().id

    def broken(*_args, **_kwargs):
        raise DeviceError("this microphone is in use", code="mic_busy", hint="turn it off")

    monkeypatch.setattr(flow, "check_microphone", broken)
    body = _finished(page, page("POST", f"/{device}/test/microphone")[1]["data"]["job"])
    assert (body["ok"], body["code"], body["hint"]) == (False, "mic_busy", "turn it off")


def test_page_errors_have_codes(page):
    assert page("POST", "/dev-00000000/talk")[0] == 404
    assert page("POST", "/setup/answer", {"values": {"id": "x"}})[1]["code"] == "invalid"
    loops = page("GET", "/ring")[1]["data"]["loops"]
    assert [item["state"] for item in loops][:2] == ["offline", "idle"]


# ── what the recogniser is told ──────────────────────────────────────────


class FakeWhisper:
    """Answers like faster-whisper, and remembers how it was asked."""

    def __init__(self, text, language="ru", no_speech=0.0, logprob=-0.1, odds=()):
        self.text, self.language, self.odds, self.asked = text, language, odds, []
        self.no_speech, self.logprob = no_speech, logprob

    def transcribe(self, _audio, **options):
        self.asked.append(options)
        segment = SimpleNamespace(text=self.text, no_speech_prob=self.no_speech, avg_logprob=self.logprob)
        return [segment], SimpleNamespace(language=options["language"] or self.language,
                                          all_language_probs=list(self.odds))


def hears(monkeypatch, model, **config):
    from navig_voice.audio import FasterWhisperTranscriber
    from navig_voice.config import VoiceConfig

    transcriber = FasterWhisperTranscriber(VoiceConfig(**config), download=False)
    monkeypatch.setattr(transcriber, "load", lambda: model)
    return transcriber


def test_a_neighbouring_language_is_replaced_by_a_spoken_one(monkeypatch):
    model = FakeWhisper(" запиши идею ", language="uk", odds=[("uk", 0.6), ("ru", 0.3), ("en", 0.1)])
    transcriber = hears(monkeypatch, model)
    assert transcriber.transcribe("audio") == "запиши идею" and transcriber.language == "ru"
    assert [a["language"] for a in model.asked] == [None, "ru"]


def test_silence_and_the_echoed_hint_are_not_speech(monkeypatch):
    from navig_voice.audio import VOCABULARY

    assert hears(monkeypatch, FakeWhisper(VOCABULARY)).transcribe("audio") == ""
    invented = FakeWhisper("Субтитры сделал кто-то", no_speech=0.9, logprob=-1.2)
    assert hears(monkeypatch, invented).transcribe("audio") == ""


def test_the_hint_holds_names_and_never_a_command():
    """Whisper can repeat its hint over noise, so no line of it may do anything."""
    from navig_voice import nlu
    from navig_voice.audio import VOCABULARY

    for language in ("en", "fr", "ru"):
        for part in (VOCABULARY, *VOCABULARY.split(",")):
            assert nlu.parse(part.strip(), language).intent == nlu.UNKNOWN_INTENT


def test_looking_for_a_model_reads_the_disk_and_loads_nothing(monkeypatch, tmp_path):
    import sys

    constants = pytest.importorskip("huggingface_hub.constants")
    from navig_voice import audio

    monkeypatch.setattr(constants, "HF_HUB_CACHE", str(tmp_path))
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    assert not audio.model_present("small")
    snapshot = tmp_path / "models--Systran--faster-whisper-small" / "snapshots" / "abc"
    snapshot.mkdir(parents=True)
    assert not audio.model_present("small")
    (snapshot / "model.bin").write_bytes(b"x")
    assert audio.model_present("small") and not audio.model_present("base")


def test_a_speaker_uses_the_better_model_and_the_owner_can_still_choose(monkeypatch, home):
    from navig_voice.config import VoiceConfig

    assert VoiceConfig.for_speaker().asr_model == "small"
    monkeypatch.setattr("navig_sdk.settings.get", lambda _plugin, key: {"asr.model": "tiny"}.get(key))
    assert VoiceConfig.for_speaker().asr_model == "tiny"


def test_the_test_sound_can_be_heard_and_is_never_loud() -> None:
    """A headset owner did not hear the first version: too quiet, and over before the link woke."""
    np = pytest.importorskip("numpy")
    from navig_voice import player

    wave = np.abs(player.chime_wave(0.5))
    assert not wave[: player.RATE].any()  # a wireless link needs a moment to wake
    assert wave.max() == pytest.approx(0.25, abs=0.01)
    assert (wave > 0.1).sum() / player.RATE > 0.8  # seconds of clearly audible sound
    assert np.abs(player.chime_wave(1.0)).max() <= 0.36
    assert np.abs(player.chime_wave(0.05)).max() < 0.03  # the owner's volume limit still rules


def test_a_slightly_changed_hint_is_still_not_speech(monkeypatch):
    # Heard from a live headset turn in which nobody spoke.
    assert hears(monkeypatch, FakeWhisper("Navig writes Schema, OBS and Neuron.")).transcribe("audio") == ""
    spoken = "Navig, write down in Schema that OBS and Neuron need an update"
    assert hears(monkeypatch, FakeWhisper(spoken)).transcribe("audio") == spoken
    assert hears(monkeypatch, FakeWhisper("Navig, запиши в Schema идею")).transcribe("audio")


def test_run_events_are_one_line_each_and_arrive_at_once(monkeypatch):
    from navig_voice.commands import devices

    class Pipe:
        def __init__(self) -> None:
            self.waiting, self.arrived = "", ""

        def write(self, text: str) -> None:
            self.waiting += text

        def flush(self) -> None:
            self.arrived, self.waiting = self.arrived + self.waiting, ""

    pipe = Pipe()
    monkeypatch.setattr(devices.sys, "stdout", pipe)
    show = devices._printer(True)
    show({"event": "heard", "text": "запиши\nидею"})
    show({"event": "state", "state": "idle"})
    lines = pipe.arrived.splitlines()
    assert [json.loads(line)["event"] for line in lines] == ["heard", "state"] and "запиши" in lines[0]


def test_the_space_name_as_the_recogniser_spells_it_in_russian():
    from navig_voice import nlu

    # The owner's live sentence as the local model wrote it; core then matches "схему" to schema.
    parsed = nlu.parse("запиши в схему идею про ночную эферу", "ru")
    assert (parsed.intent, parsed.slots["space"], parsed.slots["hint"]) == ("notes.add", "схему", "idea")


def test_radio_is_fetched_under_an_honest_name(monkeypatch):
    """SomaFM answers 403 to a player that calls itself a browser."""
    from navig_sdk import ssrf

    from navig_voice import player

    def refuse(url, **options):
        assert options["headers"]["User-Agent"] == "NAVIG-Voice"
        raise player.StationError("seen")

    monkeypatch.setattr(ssrf, "safe_get", refuse)
    with pytest.raises(player.StationError, match="seen"):
        next(iter(player._fetch_stream("https://radio.example/live")))


# ── announcements and "stop" ─────────────────────────────────────────────


def test_mute_and_stop_work_during_an_announcement(serving):
    serving.said.hold.clear()
    serving.announce("Time's up: tea.", "en")
    assert until(serving.said.started.is_set) and serving.state == "speaking"
    assert runtime.send(serving.profile.id, "mute")
    assert serving.state == "muted" and serving.said.finished == []


def test_an_alarm_rings_while_the_microphone_is_muted(serving, monkeypatch):
    runtime.send(serving.profile.id, "mute")
    due = [SimpleNamespace(speech="Wake up.", language="en"), SimpleNamespace(speech="Tea.", language="en")]
    monkeypatch.setattr(serving.engine, "due_announcements", lambda: [due.pop(0)] if due else [])
    assert until(lambda: serving.said.finished == ["Wake up.", "Tea."])
    assert serving.state == "muted" and serving.room.open == 0 and not serving.talk()


def test_stop_silences_an_alarm_while_muted(serving):
    runtime.send(serving.profile.id, "mute")
    serving.said.hold.clear()
    serving.announce("Wake up.", "en")
    assert until(serving.said.started.is_set) and serving.state == "muted"
    assert runtime.send(serving.profile.id, "stop")
    assert serving.said.finished == [] and serving.state == "muted"


def test_a_muted_alarm_waits_for_an_unplugged_speaker(serving, monkeypatch):
    runtime.send(serving.profile.id, "mute")
    speak, gone, looked = serving.voice.speak, [True], []

    def plugged_in():
        looked.append(1)
        if gone[0]:
            raise DeviceError("the speaker is gone", code="output_missing")

    def speaking(*args):
        plugged_in()
        speak(*args)

    monkeypatch.setattr(serving.voice, "speak", speaking)
    monkeypatch.setattr(serving, "_refresh_audio", plugged_in)
    serving.announce("Wake up.", "en")
    assert until(lambda: len(looked) >= 3), "it keeps looking instead of giving up"
    gone[0] = False
    assert until(lambda: serving.said.finished == ["Wake up."])


def test_an_announcement_waits_for_the_end_of_a_turn(serving):
    serving.talk()
    assert until(lambda: serving.room.open == 1)
    serving.announce("Time's up: tea.", "en")
    assert serving.said.finished == []
    serving.room.go.set()
    assert until(lambda: "Time's up: tea." in serving.said.finished)


def test_an_unplugged_speaker_does_not_lose_the_alarm(serving, monkeypatch):
    speak, broken = serving.voice.speak, [True]

    def flaky(*args):
        if broken.pop() if broken else False:
            raise DeviceError("the speaker is gone", code="output_missing")
        speak(*args)

    monkeypatch.setattr(serving.voice, "speak", flaky)
    serving.announce("Alarm.", "en")
    assert until(lambda: serving.said.finished == ["Alarm."])
    assert serving.thread.is_alive()


def test_a_damaged_timer_file_does_not_end_the_speaker(serving, home):
    (home / "voice" / "timers.json").write_text("{broken", encoding="utf-8")
    assert until(lambda: "timers.json" in serving.last_error)
    assert serving.thread.is_alive() and serving.talk()


class Playing:
    title, volume, stopped = "FIP", 60, False

    def pause(self): ...

    def resume(self): ...

    def stop(self):
        self.stopped, self.title = True, ""

    def set_volume(self, level):
        self.volume = round(level * 100)


def test_stop_is_obeyed_whatever_the_speaker_may_do(home, navig):
    player = Playing()
    engine = engine_for(speaker(allow=("notes",)), navig, player=player)
    assert engine.ask("стоп").ok and player.stopped
    assert engine.ask("stop").ok and navig.calls == []


def test_leaving_a_question_does_not_stop_the_radio(home, navig):
    player = Playing()
    engine = engine_for(speaker(allow=("media",)), navig, player=player)
    for said in ("cancel", "never mind"):
        assert engine.ask(said).intent == "session.stop" and not player.stopped


def test_louder_is_relative_and_bounded(home, navig):
    player = Playing()
    engine = engine_for(speaker(allow=("media",)), navig, player=player)
    assert engine.ask("louder").ok and player.volume == 75
    for _ in range(3):
        engine.ask("громче")
    assert player.volume == 100
    assert engine.ask("тише").ok and player.volume == 85


def test_cancel_ends_a_question_and_is_not_its_answer(make_engine):
    engine = make_engine()
    assert engine.ask("turn on").needs_slot
    assert engine.ask("cancel").intent == "session.stop" and not engine.session.waiting


def test_a_station_is_found_by_its_name_alone(home, navig):
    engine = engine_for(speaker(allow=("media",)), navig, player=Playing())
    engine.config.radio["France Inter"] = "https://radio.example/inter"
    for said in ("mets France Inter", "включи France Inter", "turn on France Inter"):
        parsed = engine._parse(said, None)
        assert (parsed.intent, parsed.slot("query")) == ("media.play", "France Inter")
