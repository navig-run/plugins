"""One speaker, running: listen when asked, answer once, stop at once.

The runtime owns a single state — offline, idle, listening, processing, speaking, muted or
error — and every surface (ring, terminal, settings page) only shows it. Rules that hold
whatever happens elsewhere:

* **Mute wins.** It closes the microphone, drops what was heard and cancels the turn. A
  hardware mute can never be undone from software.
* **A cancelled turn never speaks.** Each turn has its own cancel flag; late speech
  recognition or a late AI answer finds it set and is dropped.
* **Nothing is replayed.** Commands from other processes expire after a few seconds, and a
  restart ignores whatever was asked before it.
* **Audio is never stored.** Captured sound lives in memory until it is transcribed.
"""

from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, Protocol

from navig_voice import paths
from navig_voice.devices import DeviceError, DeviceProfile, DeviceStore, now_iso
from navig_voice.locking import FileLock, LockBusy, is_held
from navig_voice.ring import Ring
from navig_voice.store import StateError, read_json, write_json

_log = logging.getLogger(__name__)

COMMANDS = ("talk", "stop", "mute", "unmute", "quit")
COMMAND_TTL = 5.0
POLL = 0.1
SLEEP_GAP = 15.0
HEARTBEAT = 15.0
OUTBOX_EVERY = 60.0
ANNOUNCE_RETRIES = 3


class Microphone(Protocol):
    def capture(self, cancel: threading.Event, on_level: Callable[[float], None]) -> Any:
        """Audio of one utterance, or ``None`` when nothing was said or it was cancelled."""

    def hardware_muted(self) -> bool | None:
        """The physical switch: ``None`` when the device cannot tell."""


class Voice(Protocol):
    def speak(self, text: str, language: str, cancel: threading.Event,
              on_level: Callable[[float], None]) -> None: ...


# ── what other processes see ─────────────────────────────────────────────


def _file(kind: str, device_id: str) -> Path:
    return paths.voice_dir() / kind / f"{device_id}.json"


def capture_lock_path(input_id: str) -> Path:
    """One lock per microphone, shared by every navig-voice process."""
    import hashlib  # noqa: PLC0415

    return paths.voice_dir() / "locks" / f"mic-{hashlib.sha256(input_id.encode()).hexdigest()[:16]}.lock"


def _run_lock(device_id: str) -> Path:
    return paths.voice_dir() / "locks" / f"{device_id}.lock"


def is_running(device_id: str) -> bool:
    return is_held(_run_lock(device_id))


def status(device_id: str) -> dict[str, Any]:
    """The live state. A dead process cannot look alive: its lock is gone."""
    running = is_running(device_id)
    data = read_json(_file("run", device_id)) if running else {}
    return {"running": running, "state": data.get("state", "offline") if running else "offline",
            "muted": is_muted(device_id), "last_error": data.get("last_error", ""),
            "last_turn": data.get("last_turn"), "since": data.get("since", "")}


def start_problem(device_id: str) -> str:
    """Why the last start failed. Kept in the state file, which outlives the process."""
    return str(read_json(_file("run", device_id)).get("last_error") or "")


def record_problem(device_id: str, message: str) -> None:
    write_json(_file("run", device_id), {"state": "offline", "since": now_iso(), "last_error": message})


def is_muted(device_id: str) -> bool:
    return read_json(_file("control", device_id)).get("muted") is True


def send(device_id: str, command: str, *, wait: float = 3.0) -> bool:
    """Ask a running speaker to do something; True once it confirmed.

    Mute is written down first, so it also holds for a speaker that is starting.
    """
    if command not in COMMANDS:
        raise ValueError(f"unknown command {command!r}")
    path = _file("control", device_id)
    nonce = secrets.token_hex(8)
    with FileLock(path.with_suffix(".lock")):
        data = read_json(path)
        if command in ("mute", "unmute"):
            data["muted"] = command == "mute"
        data.update(command=command, nonce=nonce, at=time.time())
        write_json(path, data)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and is_running(device_id):
        if read_json(_file("run", device_id)).get("ack") == nonce:
            return True
        time.sleep(0.05)
    # "quit" is confirmed by a process that is already gone when we look.
    return read_json(_file("run", device_id)).get("ack") == nonce


# ── the runtime ──────────────────────────────────────────────────────────


class SpeakerRuntime:
    """The state machine around one engine, one microphone and one voice."""

    def __init__(self, profile: DeviceProfile, *, engine: Any, microphone: Microphone, transcriber: Any,
                 voice: Voice, ring: Ring | None = None, player: Any = None,
                 on_event: Callable[[dict[str, Any]], None] | None = None,
                 wake: Callable[[threading.Event], bool] | None = None,
                 refresh_audio: Callable[[], None] | None = None) -> None:
        self.profile = profile
        self.engine = engine
        self.microphone = microphone
        self.transcriber = transcriber
        self.voice = voice
        self.ring = ring
        self.player = player
        self.wake = wake
        self._refresh_audio = refresh_audio
        self._on_event = on_event or (lambda event: None)
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._worker: threading.Thread | None = None
        self._wake_cancel = threading.Event()
        self._wake_thread: threading.Thread | None = None
        self._quit = threading.Event()
        #: The physical switch is on. Kept apart from `muted`: software cannot clear it.
        self._switch = False
        #: One turn at a time reaches the engine, even when speech recognition of a stopped
        #: turn is still finishing.
        self._engine_lock = threading.Lock()
        #: One id per spoken turn; a repeat of the same id has no second effect.
        self.new_turn_id: Callable[[], str] = lambda: secrets.token_hex(12)
        self._ack = ""
        self._since = now_iso()
        self.last_error = ""
        self.last_turn: dict[str, Any] | None = None
        #: Timers and alarms waiting for a quiet moment: ``[text, language, failed attempts]``.
        self._due: list[list[Any]] = []
        self.state = "idle"
        self.muted = is_muted(profile.id)
        if self.muted:
            self.state = "muted"

    # ── state ────────────────────────────────────────────────────────────

    def _set(self, state: str, error: str = "") -> None:
        with self._lock:
            self.state = "muted" if self.muted or self._switch else state
            self._since = now_iso()
            if error:
                self.last_error = error
        if self.ring is not None:
            self.ring.update(self.state)
        self._publish()
        self._on_event({"event": "state", "state": self.state, **({"error": error} if error else {})})

    def _show(self, cancel: threading.Event, state: str) -> bool:
        """Move a turn on, unless it was cancelled a moment ago."""
        with self._lock:
            if cancel.is_set():
                return False
            self._set(state)
            return True

    def _publish(self) -> None:
        with self._lock:
            data = {"state": self.state, "since": self._since, "beat": now_iso(), "pid": os.getpid(),
                    "ack": self._ack, "last_error": self.last_error, "last_turn": self.last_turn}
            try:
                write_json(_file("run", self.profile.id), data)
            except OSError as exc:  # showing the state must never stop the speaker
                _log.debug("state file not written: %s", exc)

    def _loudness(self, level: float) -> None:
        if self.ring is not None:
            self.ring.update(self.state, level)
        self._on_event({"event": "level", "level": round(level, 3)})

    # ── controls ─────────────────────────────────────────────────────────

    def talk(self) -> bool:
        """Start listening. Talking over an answer stops the answer first."""
        if self.muted or self._switch or self.microphone.hardware_muted():
            self._on_event({"event": "refused", "reason": "muted"})
            return False
        if self.state == "listening":
            return True
        self.stop()
        with self._lock:
            self._cancel = threading.Event()
            self._worker = threading.Thread(target=self._turn, args=(self._cancel,),
                                            name="navig-voice-turn", daemon=True)
            self._set("listening")
            self._worker.start()
        return True

    def wait(self, timeout: float) -> bool:
        """Block until the current turn is over (simulation and tests)."""
        worker = self._worker
        if worker is not None:
            worker.join(timeout)
        return worker is None or not worker.is_alive()

    def stop(self) -> None:
        """End whatever is going on: capture, thinking, speech and media."""
        with self._lock:
            self._cancel.set()
            if self.state not in ("idle", "muted"):
                self._set("idle")
        self._end_wake()
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=5)
        self._worker = None

    def mute(self) -> None:
        self.muted = True
        with self._lock:
            self._cancel.set()
            self._set("muted")  # shown at once, before the turn has wound down
        self.stop()

    def _follow_switch(self) -> None:
        """Obey the physical mute switch in both directions."""
        on = bool(self.microphone.hardware_muted())
        if on == self._switch:
            return
        self._switch = on
        if on:
            self.stop()
        self._set("idle")  # shown as muted while either mute is on

    def unmute(self) -> bool:
        if self._switch or self.microphone.hardware_muted():
            self._on_event({"event": "refused", "reason": "hardware_mute"})
            return False
        self.muted = False
        self._set("idle")
        return True

    def close(self) -> None:
        self._quit.set()
        self.stop()
        if self.player is not None:
            self.player.stop()
        if self.ring is not None:
            self.ring.close()

    # ── one turn ─────────────────────────────────────────────────────────

    def _turn(self, cancel: threading.Event) -> None:
        try:
            follow_up = True
            while follow_up and not cancel.is_set():
                follow_up = self._one_turn(cancel)
        except DeviceError as exc:
            if not cancel.is_set():
                self._set("error", f"{exc} {exc.hint}".strip())
        except Exception as exc:  # noqa: BLE001 - the speaker must survive any single turn
            _log.exception("turn failed")
            if not cancel.is_set():
                self._set("error", f"{type(exc).__name__}: {exc}")
        finally:
            if self.player is not None:
                self.player.duck(False)
            # Only the turn that still owns the state may end it.
            if cancel is self._cancel and self.state != "error":
                self._show(cancel, "idle")

    def _one_turn(self, cancel: threading.Event) -> bool:
        """Listen, understand, answer. True when the answer was a question."""
        started = time.monotonic()
        if self.player is not None:
            self.player.duck(True)
        if self.state != "listening" and not self._show(cancel, "listening"):
            return False
        audio = self.microphone.capture(cancel, self._loudness)
        heard_at = time.monotonic()
        if audio is None or not self._show(cancel, "processing"):
            return False
        text = str(self.transcriber.transcribe(audio) or "").strip()
        del audio
        language = getattr(self.transcriber, "language", "") or None
        transcribed_at = time.monotonic()
        if cancel.is_set() or not text:
            return False
        self._on_event({"event": "heard", "text": text, "language": language or ""})
        with self._engine_lock:
            if cancel.is_set():
                return False
            self.engine.cancelled = cancel.is_set
            reply = self.engine.ask(text, language, turn_id=self.new_turn_id())
        answered_at = time.monotonic()
        # Metadata only: what was said stays out of the state file.
        self.last_turn = {"at": now_iso(), "ok": reply.ok, "intent": reply.intent, "language": reply.language,
                          "listen_ms": _ms(started, heard_at), "transcribe_ms": _ms(heard_at, transcribed_at),
                          "answer_ms": _ms(transcribed_at, answered_at)}
        self._on_event({"event": "reply", **reply.as_dict()})
        if not self._show(cancel, "speaking"):
            return False
        self.voice.speak(reply.speech, reply.language, cancel, self._loudness)
        return bool(reply.needs_slot) and not cancel.is_set()

    def announce(self, text: str, language: str) -> None:
        """Say something nobody asked for just now, as soon as it is quiet."""
        self._due.append([text, language, 0])
        self._announce_next()

    def _announce_next(self) -> None:
        """Speak one waiting announcement on its own thread, so stop and mute still work.

        Mute closes the microphone, not the speaker: an alarm still rings.
        """
        if not self._due or not self._quiet():
            return
        if self._due[0][2] and self._refresh_audio is not None:  # it failed: is the speaker back?
            try:
                self._refresh_audio()
            except DeviceError:
                return
        self._end_wake()  # it must not hear its own name in the announcement
        with self._lock:
            if not self._due or not self._quiet():
                return
            due = self._due.pop(0)
            self._cancel = threading.Event()
            self._worker = threading.Thread(target=self._say, args=(due, self._cancel),
                                            name="navig-voice-announce", daemon=True)
            self._set("speaking")
            self._worker.start()

    def _quiet(self) -> bool:
        """Nobody is being heard or answered. While muted the state never says "speaking"."""
        worker = self._worker
        return self.state in ("idle", "muted") and (worker is None or not worker.is_alive())

    def _say(self, due: list[Any], cancel: threading.Event) -> None:
        text, language, failed = due
        try:
            if self.player is not None:
                self.player.duck(True)
            self.voice.speak(text, language, cancel, self._loudness)
        except Exception as exc:  # noqa: BLE001 - an unplugged speaker must not lose the alarm
            _log.warning("announcement failed: %s", type(exc).__name__)
            if not cancel.is_set():
                if failed < ANNOUNCE_RETRIES:
                    self._due.insert(0, [text, language, failed + 1])
                self._set("error", f"{exc} {getattr(exc, 'hint', '')}".strip())
        finally:
            if self.player is not None:
                self.player.duck(False)
            if self.state != "error":
                self._show(cancel, "idle")

    # ── the loop ─────────────────────────────────────────────────────────

    def serve(self, *, store: DeviceStore | None = None) -> str:
        """Run until told to quit or no longer allowed. Returns the reason."""
        store = store or DeviceStore()
        control = _file("control", self.profile.id)
        # Whatever was asked before this process started is history.
        self._ack = str(read_json(control).get("nonce") or "")
        # A short wait: a status check holds this lock for an instant.
        run = FileLock(_run_lock(self.profile.id), timeout=0.5)
        mic = FileLock(capture_lock_path(self.profile.input_id or self.profile.id), timeout=0)
        try:
            run.acquire()
        except LockBusy:
            raise DeviceError(f"{self.profile.label} is already running", code="already_running",
                              hint="use: navig assistant talk") from None
        try:
            mic.acquire()
        except LockBusy:
            run.release()
            raise DeviceError("another speaker already uses this microphone", code="mic_busy",
                              hint="stop it, or choose another microphone") from None
        try:
            self._set(self.state)
            return self._loop(store, control)
        finally:
            self.close()
            self.state = "offline"
            self._publish()
            mic.release()
            run.release()

    def _loop(self, store: DeviceStore, control: Path) -> str:
        next_check = next_flush = next_beat = 0.0
        wall = time.time()
        while not self._quit.is_set():
            now = time.monotonic()
            if time.time() - wall > SLEEP_GAP:
                self._woke_up()
            wall = time.time()
            self._poll_control(control)
            self._follow_switch()
            if now >= next_check:
                next_check = now + 1.0
                reason = self._still_allowed(store)
                if reason:
                    return reason
                if self.state == "error":
                    self._recover()
                if self.state in ("idle", "muted"):
                    self._collect_due()
                    self._announce_next()
            if now >= next_flush and self.state == "idle":
                next_flush = now + OUTBOX_EVERY
                self._flush()
            if now >= next_beat:
                next_beat = now + HEARTBEAT
                self._publish()
            self._listen_for_wake()
            self._quit.wait(POLL)
        return "stopped"

    def _collect_due(self) -> None:
        try:
            self._due.extend([due.speech, due.language, 0] for due in self.engine.due_announcements())
        except (StateError, LockBusy, OSError) as exc:  # a damaged file must not end the speaker
            if self.last_error != str(exc):
                self.last_error = str(exc)
                _log.warning("timers and alarms cannot be read: %s", exc)

    def _poll_control(self, path: Path) -> None:
        try:
            data = read_json(path)
        except StateError as exc:  # the next look, a moment later, will tell
            _log.warning("control file not read: %s", exc)
            return
        nonce = str(data.get("nonce") or "")
        if not nonce or nonce == self._ack:
            return
        command, age = data.get("command"), time.time() - float(data.get("at") or 0)
        if not -COMMAND_TTL <= age <= COMMAND_TTL and command != "mute":
            _log.info("ignored a %.0f s old %s command", age, command)
        elif command == "quit":
            self._quit.set()
        elif command in ("talk", "stop", "mute", "unmute"):
            getattr(self, command)()
            if command == "stop":
                self._due.clear()
                if self.player is not None:
                    self.player.stop()
        self._ack = nonce
        self._publish()

    def _still_allowed(self, store: DeviceStore) -> str:
        """Re-read the profile, so disable and revoke act on a running speaker."""
        try:
            current = store.get(self.profile.id)
        except DeviceError as exc:
            # An unreadable config keeps the last known permissions for a turn in progress,
            # but a missing or damaged profile is no permission at all.
            return "" if exc.code == "config_unreadable" else exc.code
        blocked = current.blocked()
        if blocked is not None:
            return blocked.code
        if (current.input_id, current.output_id, current.mode) != (
                self.profile.input_id, self.profile.output_id, self.profile.mode):
            return "changed"
        self.profile = self.engine.device = current
        return ""

    def _recover(self) -> None:
        """Leave the error state once its cause is gone (a speaker plugged back in)."""
        if self._refresh_audio is None:
            self._set("idle")
            return
        try:
            self._refresh_audio()
        except DeviceError:
            return
        self._set("idle")

    def _woke_up(self) -> None:
        """After sleep every handle is stale and nobody is still waiting for an answer."""
        self.stop()
        if self._refresh_audio is not None:
            try:
                self._refresh_audio()
            except DeviceError as exc:
                self._set("error", f"{exc} {exc.hint}".strip())

    def _flush(self) -> None:
        from navig_voice.skills.notes import flush_outbox  # noqa: PLC0415
        from navig_voice.turns import Outbox  # noqa: PLC0415

        outbox = Outbox()
        if outbox.items():
            threading.Thread(target=flush_outbox, name="navig-voice-outbox", daemon=True,
                             args=(outbox, self.engine.runner, self.engine.config.navig_bin)).start()

    # ── wake word ────────────────────────────────────────────────────────

    def _listen_for_wake(self) -> None:
        if self.wake is None or self.state != "idle" or self._wake_thread is not None:
            return
        self._wake_cancel = cancel = threading.Event()

        def wait() -> None:
            try:
                heard = self.wake(cancel)
            except Exception as exc:  # noqa: BLE001 - push-to-talk must keep working
                self.wake = None
                self.last_error = f"the wake word stopped: {exc}"
                self._publish()
                return
            finally:
                self._wake_thread = None
            if heard and not cancel.is_set():
                self.talk()

        self._wake_thread = threading.Thread(target=wait, name="navig-voice-wake", daemon=True)
        self._wake_thread.start()

    def _end_wake(self) -> None:
        thread = self._wake_thread
        self._wake_cancel.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)


def _ms(start: float, end: float) -> int:
    return int(round((end - start) * 1000))


__all__ = ["COMMANDS", "SpeakerRuntime", "capture_lock_path", "is_muted", "is_running", "send", "status"]
