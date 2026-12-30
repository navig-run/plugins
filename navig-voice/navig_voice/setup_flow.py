"""Add a speaker: one resumable conversation, driven by the terminal or the settings page.

Everything the owner answers goes into a draft. The configured speakers are not touched
until :meth:`SetupFlow.save`, so cancelling at any point changes nothing. Running setup
again edits the same speaker.
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import replace
from typing import Any, Callable

from navig_voice import adapters, endpoints, paths, runtime, startup
from navig_voice.audio import SAMPLE_RATE, FasterWhisperTranscriber, model_present
from navig_voice.config import VoiceConfig
from navig_voice.devices import (
    CAPABILITIES,
    DeviceError,
    DeviceProfile,
    DeviceStore,
    Evidence,
    host_id,
    new_id,
    now_iso,
)
from navig_voice.home import json_payload
from navig_voice.locking import FileLock, LockBusy
from navig_voice.probes import Probe
from navig_voice.store import read_json, write_json

STEPS = ("location", "speaker", "audio", "behavior", "prove")
#: What an answer may change. Ids, host, revision and revocation are never typed in.
EDITABLE = frozenset({"label", "mode", "room", "input_id", "output_id", "language", "wake", "allow",
                      "chat_model", "cloud_chat", "volume_limit", "autostart", "inventory_ref"})
TEST_NOTE = "NAVIG speaker test"

#: Capsula hardware nobody can reach on its stock software. Never shown as anything else.
CAPSULA_ONLY = ("builtin_microphone", "hardware_mute", "touch", "led_ring", "native_wake_word",
                "startup_without_vk", "vk_independence")
_UNTESTED = frozenset({"startup_without_vk", "vk_independence"})
_NO_ACCESS = "the Capsula's stock software offers no supported access"


class SetupFlow:
    """The controller. Holds no state of its own: the draft on disk is the state."""

    def __init__(self, *, config: VoiceConfig | None = None, store: DeviceStore | None = None,
                 runner: Any = None, probe: Probe | None = None) -> None:
        self.config = config or VoiceConfig.for_speaker()
        self.store = store or DeviceStore()
        self.evidence = Evidence()
        self.probe = probe or Probe()
        self._runner = runner
        self.path = paths.voice_dir() / "setup.json"

    @property
    def runner(self) -> Any:
        if self._runner is None:
            from navig_voice.tts import run_process  # noqa: PLC0415

            self._runner = run_process
        return self._runner

    # ── the draft ────────────────────────────────────────────────────────

    def draft(self) -> dict[str, Any]:
        return read_json(self.path)

    def _write(self, draft: dict[str, Any]) -> None:
        write_json(self.path, draft)

    def begin(self, *, kind: str = "capsula", device_id: str = "", mode: str = "", restart: bool = False) -> dict[str, Any]:
        """Start, or pick up where a previous run stopped."""
        draft = self.draft()
        if draft and not restart and (not device_id or draft["profile"]["id"] == device_id):
            if mode and mode != draft["profile"]["mode"]:
                return self.answer(mode=mode)
            return self.state()
        profile = self.store.get(device_id) if device_id else self._existing(kind, mode)
        if profile is None:
            label = "VK Capsula" if kind == "capsula" else "Speaker"
            profile = DeviceProfile(id=new_id(), kind=kind, label=label)
        profile = replace(profile, host=host_id(), mode=mode or profile.mode)
        self._write({"version": 1, "step": STEPS[0], "started": now_iso(),
                     "profile": DeviceProfile.from_dict(profile.as_dict()).as_dict()})
        return self.state()

    def _existing(self, kind: str, mode: str) -> DeviceProfile | None:
        """A second run edits the speaker that is already here instead of adding a twin."""
        good, _bad = self.store.all()
        mine = [p for p in good if p.kind == kind and p.host == host_id()
                and (p.mode == mode or (not mode and p.mode != "simulated"))]
        return mine[0] if len(mine) == 1 else None

    def profile(self) -> DeviceProfile:
        draft = self.draft()
        if not draft:
            raise DeviceError("no setup is in progress", code="no_setup", hint="navig assistant setup --device capsula")
        return DeviceProfile.from_dict(draft["profile"])

    def answer(self, step: str = "", **values: Any) -> dict[str, Any]:
        """Record answers and move to *step*. An invalid answer changes nothing."""
        unknown = set(values) - EDITABLE
        if unknown:
            raise DeviceError(f"unknown setting: {', '.join(sorted(unknown))}", code="invalid")
        if step and step not in STEPS:
            raise DeviceError(f"unknown step '{step}'", code="invalid")
        profile = self.profile()
        for kind, id_key, name_key in ((endpoints.INPUT, "input_id", "input_name"),
                                       (endpoints.OUTPUT, "output_id", "output_name")):
            if id_key in values and values[id_key] != getattr(profile, id_key):
                values[name_key] = endpoints.find(values[id_key], kind).name if values[id_key] else ""
        changed = DeviceProfile.from_dict({**profile.as_dict(), **values})
        if changed.mode == "native":
            raise DeviceError("the Capsula cannot run the assistant itself", code="native_unavailable",
                              hint=f"{_NO_ACCESS}; choose companion mode")
        self._write({**self.draft(), "step": step or self.draft()["step"], "profile": changed.as_dict()})
        return self.state()

    def cancel(self) -> bool:
        """Forget the draft. Configured speakers, and what they proved, stay as they are."""
        draft = self.draft()
        if not draft:
            return False
        device_id = draft["profile"]["id"]
        self.path.unlink(missing_ok=True)
        if not self._saved(device_id):
            self.evidence.forget(device_id)
        return True

    def _saved(self, device_id: str) -> DeviceProfile | None:
        try:
            return self.store.get(device_id)
        except DeviceError:
            return None

    # ── what a page or a terminal shows ──────────────────────────────────

    def state(self) -> dict[str, Any]:
        draft = self.draft()
        if not draft:
            return {"active": False, "steps": list(STEPS)}
        profile = self.profile()
        return {"active": True, "step": draft["step"], "steps": list(STEPS), "profile": profile.as_dict(),
                "changes": self.changes(), "blockers": self.blockers(profile), "readiness": self.readiness(profile),
                "capabilities": list(CAPABILITIES)}

    def changes(self) -> list[dict[str, Any]]:
        """What saving would change, field by field."""
        new = self.profile()
        saved = self._saved(new.id)
        before = saved.as_dict() if saved else {}
        hidden = {"id", "revision", "schema", "created_at", "updated_at", "host"}
        return [{"field": key, "from": before.get(key), "to": value} for key, value in new.as_dict().items()
                if key not in hidden and before.get(key) != value]

    def blockers(self, profile: DeviceProfile) -> list[dict[str, str]]:
        """What still stops this speaker from being saved."""
        found: list[dict[str, str]] = []
        if profile.mode == "simulated":
            return found
        for kind in (endpoints.OUTPUT, endpoints.INPUT):
            try:
                endpoints.find(profile.output_id if kind == endpoints.OUTPUT else profile.input_id, kind)
            except DeviceError as exc:
                found.append({"code": exc.code, "message": str(exc), "hint": exc.hint})
        if not found and self._verified(profile, "output") is None:
            found.append({"code": "output_unconfirmed", "message": "the test sound was not confirmed yet",
                          "hint": "play it, and confirm which speaker you heard"})
        if profile.wake == "wake-word":
            ready, detail = adapters.wake_support(self.config, self.probe)
            if not ready:
                found.append({"code": "wake_unavailable", "message": detail, "hint": "choose push-to-talk"})
        return found

    def _verified(self, profile: DeviceProfile, check: str) -> dict[str, Any] | None:
        item = self.evidence.get(profile.id, check, binding=endpoints.binding(profile))
        return item if item and item["ok"] else None

    def readiness(self, profile: DeviceProfile) -> dict[str, dict[str, str]]:
        """Each part on its own: ``verified``, ``ready``, ``unavailable`` or ``unknown``."""
        rows: dict[str, dict[str, str]] = {}

        def row(name: str, state: str, detail: str = "", at: str = "") -> None:
            rows[name] = {"state": state, "detail": detail, **({"at": at} if at else {})}

        simulated = profile.mode == "simulated"
        for name, kind, check, eid in (("input", endpoints.INPUT, "microphone", profile.input_id),
                                       ("output", endpoints.OUTPUT, "output", profile.output_id)):
            if simulated:
                row(name, "simulated", "no real audio is used")
                continue
            try:
                endpoint = endpoints.find(eid, kind)
            except DeviceError as exc:
                row(name, "unavailable", str(exc))
                continue
            seen = self._verified(profile, check)
            row(name, "verified" if seen else "ready", endpoint.name, seen["at"] if seen else "")
        if not simulated:
            heard = self._verified(profile, "microphone")
            row("sample_rate", "verified" if heard else "unknown", f"recording at {SAMPLE_RATE // 1000} kHz, mono")
            row("simultaneous_audio", "unknown", "not needed: it listens and speaks in turns")
            row("echo_cancellation", "unavailable", "none: the microphone is closed while the speaker talks")
        note = self._verified(profile, "note")
        row("notes", "verified" if note else "unknown", (note or {}).get("detail", "no test note was saved yet"),
            (note or {}).get("at", ""))
        if not self.probe.module("faster_whisper"):
            row("speech_recognition", "unavailable", 'navig store install "pip:navig-voice[capsula]"')
        elif not model_present(self.config.asr_model):
            row("speech_recognition", "unavailable",
                f"the model {self.config.asr_model} is not downloaded: navig assistant setup --download-model")
        else:
            row("speech_recognition", "ready", f"local · {self.config.asr_model}")
        row("ai_answers", *self._ai_row(profile))
        ffmpeg = self.probe.command("ffmpeg")
        stations = len(self.config.radio)
        row("media", "ready" if "media" in profile.allow else "unavailable",
            f"{stations} approved stations · radio and files {'ready' if ffmpeg else 'need ffmpeg'}"
            if "media" in profile.allow else "not allowed for this speaker")
        wake, detail = adapters.wake_support(self.config, self.probe)
        row("wake_word", "ready" if wake and profile.wake == "wake-word" else "unavailable",
            detail if not wake or profile.wake == "wake-word" else "off; push-to-talk is used")
        if profile.kind == "capsula":
            for name in CAPSULA_ONLY:
                row(name, *(("unknown", "not tested on a real Capsula") if name in _UNTESTED
                            else ("unavailable", _NO_ACCESS)))
        return rows

    def _ai_row(self, profile: DeviceProfile) -> tuple[str, str]:
        if "chat" not in profile.allow:
            return "unavailable", "not allowed for this speaker"
        if not profile.cloud_chat:
            return "unavailable", "questions may not leave this computer"
        return "ready", profile.chat_model or "NAVIG chooses the provider"

    # ── checks. Each one is a separate, explicit request ─────────────────

    def play_chime(self, profile: DeviceProfile, output_id: str = "") -> dict[str, Any]:
        """The test sound on one named output. Only the owner can say what was heard."""
        from navig_voice import player  # noqa: PLC0415

        target = endpoints.find(output_id or profile.output_id, endpoints.OUTPUT)
        endpoints.refresh()
        try:
            player.chime(device=endpoints.index_of(target.id, endpoints.OUTPUT), gain=profile.volume_limit)
        except DeviceError:
            raise
        except Exception as exc:  # noqa: BLE001 - PortAudio's own error type is optional
            raise DeviceError("the speaker could not play", code="output_failed",
                              hint="check that it is connected and not in use") from exc
        return {"played": True, "output": target.name}

    def confirm_output(self, profile: DeviceProfile, heard: bool) -> None:
        self.evidence.record(profile.id, "output", ok=heard, binding=endpoints.binding(profile),
                             detail="confirmed by the owner" if heard else "the owner heard nothing")

    def check_microphone(self, profile: DeviceProfile, *, transcriber: Any = None,
                         microphone: Any = None, on_level: Callable[[float], None] | None = None,
                         cancel: threading.Event | None = None) -> dict[str, Any]:
        """Hear one sentence, show the words, keep neither the sound nor the words."""
        cancel = cancel or threading.Event()
        lock = FileLock(runtime.capture_lock_path(profile.input_id), timeout=0)
        try:
            lock.acquire()
        except LockBusy:
            raise DeviceError("this microphone is in use by a running speaker", code="mic_busy",
                              hint=f"navig assistant devices disable {profile.id}") from None
        peak = 0.0

        def level(value: float) -> None:
            nonlocal peak
            peak = max(peak, value)
            if on_level is not None:
                on_level(value)

        try:
            if microphone is None:
                endpoints.refresh()
                microphone = adapters.HostMicrophone(profile, self.config)
            audio = microphone.capture(cancel, level)
        finally:
            lock.release()
        if cancel.is_set():
            return {"heard": False, "text": "", "level": round(peak, 2), "hint": "stopped"}
        if audio is None:
            # Windows hands a blocked app pure silence instead of an error.
            hint = ("nothing at all arrived: allow desktop apps to use the microphone in the system "
                    "privacy settings") if peak == 0 else "speak closer to the microphone, then try again"
            self.evidence.record(profile.id, "microphone", ok=False, binding=endpoints.binding(profile), detail="silence")
            return {"heard": False, "text": "", "level": round(peak, 2), "hint": hint}
        text = (transcriber or FasterWhisperTranscriber(self.config, download=False)).transcribe(audio)
        self.evidence.record(profile.id, "microphone", ok=bool(text), binding=endpoints.binding(profile))
        return {"heard": bool(text), "text": text, "level": round(peak, 2), "hint": "" if text else "no words were recognised"}

    def note_test(self, profile: DeviceProfile, *, keep: bool = False) -> dict[str, Any]:
        """Write a real test note, read it back, and take it out again unless *keep*."""
        note_id = f"voice-test-{secrets.token_hex(6)}"
        navig = self.config.navig_bin

        def call(*args: str, text: str | None = None) -> dict[str, Any]:
            result = self.runner([navig, "inbox", *args, "--json"], 45.0, text)
            body = json_payload(result)
            if isinstance(body, dict):
                return body
            return {"ok": False, "error": "navig did not answer" if not result.missing else "navig is not installed"}

        saved = call("capture", "--stdin", "--id", note_id, "--client", "assistant", "--device", profile.id,
                     f"--title={TEST_NOTE}", text=TEST_NOTE)
        shown = call("capture-show", note_id) if saved.get("ok") else {}
        ok = bool(shown.get("found")) and str(shown.get("content") or "").strip() == TEST_NOTE
        out = {"ok": ok, "note_id": note_id, "path": saved.get("path", ""), "stored_on": saved.get("stored_on", ""),
               "error": "" if ok else str(saved.get("error") or "the note could not be read back"), "removed": False}
        if ok and not keep:
            out["removed"] = self.remove_test_note(note_id)
        self.evidence.record(profile.id, "note", ok=ok, binding=endpoints.binding(profile),
                             detail=f"saved and read back on {out['stored_on']}" if ok else out["error"])
        return out

    def remove_test_note(self, note_id: str) -> bool:
        if not note_id.startswith("voice-test-"):
            raise DeviceError("that is not a test note", code="invalid")
        result = self.runner([self.config.navig_bin, "inbox", "capture-undo", note_id, "--client", "assistant",
                              "--json"], 45.0, None)
        return bool((json_payload(result) or {}).get("ok"))

    def download_model(self) -> str:
        """Fetch the local speech model. Only ever called when the owner asked for it."""
        FasterWhisperTranscriber(self.config, download=True).load()
        return self.config.asr_model

    # ── finish and lifecycle ─────────────────────────────────────────────

    def save(self) -> DeviceProfile:
        """Make the draft the configuration, in one write."""
        profile = self.profile()
        blockers = self.blockers(profile)
        if blockers:
            raise DeviceError(blockers[0]["message"], code=blockers[0]["code"], hint=blockers[0]["hint"])
        saved = self.store.save(replace(profile, enabled=True, revoked=False, expires_at=""))
        self.path.unlink(missing_ok=True)
        self._startup(saved)
        return saved

    def _startup(self, profile: DeviceProfile) -> None:
        wanted = profile.autostart and not profile.revoked and profile.mode == "companion"
        try:
            if wanted:
                startup.enable(profile.id)
            elif startup.is_enabled(profile.id):
                startup.disable(profile.id)
        except (DeviceError, OSError) as exc:
            # The speaker is saved and works; only the login entry is not what was asked.
            self.store.update(profile.id, autostart=startup.is_enabled(profile.id))
            raise DeviceError(f"the speaker was saved, but not its login entry: {exc}", code="startup_failed",
                              hint=getattr(exc, "hint", "")) from exc

    def overview(self) -> dict[str, Any]:
        """Every speaker with its live state: what a list and the settings page show."""
        good, bad = self.store.all()
        return {
            "host": host_id(),
            "devices": [self.describe(p) for p in good],
            "problems": [{"id": key, "code": exc.code, "message": str(exc), "hint": exc.hint}
                         for key, exc in bad.items()],
            "setup": self.state(),
        }

    def describe(self, profile: DeviceProfile) -> dict[str, Any]:
        blocked = profile.blocked()
        return {
            **profile.as_dict(), "status": runtime.status(profile.id), "readiness": self.readiness(profile),
            "blocked": {"code": blocked.code, "message": str(blocked), "hint": blocked.hint} if blocked else None,
            "input_source": "simulation" if profile.mode == "simulated" else "this computer's microphone",
            "native": profile.mode == "native",
        }

    def start(self, device_id: str, *, wait: float = 20.0) -> dict[str, Any]:
        """Run the speaker in the background, and say whether it really came up."""
        profile = self.store.get(device_id)
        blocked = profile.blocked()
        if blocked is not None:
            raise blocked
        if profile.mode == "simulated":
            raise DeviceError("a simulated speaker has nothing to listen with", code="simulated",
                              hint='navig assistant simulate --text "what time is it"')
        if not runtime.is_running(device_id):
            startup.spawn(device_id)
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline and not runtime.is_running(device_id):
                time.sleep(0.2)
        if not runtime.is_running(device_id):
            problem = runtime.start_problem(device_id)
            raise DeviceError(problem or "the speaker did not start", code="not_started",
                              hint=f"to see why: navig assistant run {device_id}")
        return runtime.status(device_id)

    def set_enabled(self, device_id: str, enabled: bool) -> DeviceProfile:
        """Turning off is saved first, so a speaker that ignores the message stops anyway."""
        profile = self.store.update(device_id, enabled=enabled)
        if not enabled:
            runtime.send(device_id, "quit")
        return profile

    def revoke(self, device_id: str) -> DeviceProfile:
        profile = self.store.update(device_id, revoked=True, autostart=False)
        runtime.send(device_id, "quit")
        startup.disable(device_id)
        self.evidence.forget(device_id)
        return profile

    def repair(self, device_id: str, *, input_id: str = "", output_id: str = "") -> dict[str, Any]:
        """Bind a speaker to this computer and its current devices again."""
        profile = self.store.get(device_id)
        if profile.revoked:
            raise DeviceError(f"{profile.label} was revoked", code="revoked",
                              hint=f"navig assistant setup --id {device_id}")
        values: dict[str, Any] = {"host": host_id(), "expires_at": ""}
        for kind, chosen, id_key, name_key in ((endpoints.INPUT, input_id, "input_id", "input_name"),
                                               (endpoints.OUTPUT, output_id, "output_id", "output_name")):
            if chosen:
                endpoint = endpoints.find(chosen, kind)
                values.update({id_key: endpoint.id, name_key: endpoint.name})
        profile = self.store.update(device_id, **values)
        problems = [b for b in self.blockers(profile) if b["code"] != "output_unconfirmed"]
        return {"profile": profile.as_dict(), "problems": problems, "readiness": self.readiness(profile)}

    def remove(self, device_id: str) -> bool:
        """Remove one speaker and only what belongs to it. Notes and models stay."""
        runtime.send(device_id, "quit")
        startup.disable(device_id)
        removed = self.store.remove(device_id)
        draft = self.draft()
        if draft and draft["profile"]["id"] == device_id:
            self.path.unlink(missing_ok=True)
        if removed:
            for kind in ("run", "control"):
                (paths.voice_dir() / kind / f"{device_id}.json").unlink(missing_ok=True)
        return removed


def purge_cache() -> list[str]:
    """Delete what the speakers can rebuild. Settings, waiting notes and models stay."""
    good, _bad = DeviceStore().all()
    busy = [p.label for p in good if runtime.is_running(p.id)]
    if busy:
        raise DeviceError(f"{busy[0]} is running", code="running", hint="turn it off first")
    root, gone = paths.voice_dir(), []
    names = ["turns.json", "device-evidence.json", "setup.json"]
    for path in [*(root / n for n in names), *(root / "run").glob("dev-*.json"), *(root / "control").glob("dev-*.json"),
                 *(root / "locks").glob("*.lock")]:
        if path.is_file():
            path.unlink()
            gone.append(path.relative_to(root).as_posix())
    return gone


__all__ = ["CAPSULA_ONLY", "EDITABLE", "STEPS", "SetupFlow", "TEST_NOTE", "purge_cache"]
