"""The caption engine's runtime: mic → phrases → English → the overlay.

Runs in its own process (``python -m navig_obs.captions.run``). Everything
that can fail here fails AWAY from the stream: OBS never loads this code, so a
crash, a GPU out-of-memory or a dead microphone only stops the captions (and
the status says why); the broadcast carries on.

* Input: ffmpeg reads ONLY the operator's microphone (DirectShow), resampled
  to 16 kHz mono — never desktop audio, music or the character's voice, so the
  announcer can never caption itself. ``--file`` feeds a recording through the
  same path at real-time speed (``-re``) for measurements.
* Model: faster-whisper ``task="translate"`` with the spoken language pinned
  (FR or RU — no guessing). Falls back large-v3/cuda → small/cuda →
  small/cpu if a load fails, and says so in the status.
* Output: obs-browser page event ``events.captions`` (show profile) ``{text, lang, holdMs}``
  — the overlay that is already in every scene draws it; ``text: ""`` clears.
"""

from __future__ import annotations

import os
import queue
import re
import shutil
import statistics
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from navig_obs.captions import state as st
from navig_obs.captions import text as tx
from navig_obs.captions.segment import RATE, Segmenter



def event_name() -> str:
    """The captions page event (show profile ``events.captions``)."""
    from navig_obs.show import profile as profile_mod

    return profile_mod.active().event("captions")

FRAME_MS = 30
FRAME_BYTES = RATE * FRAME_MS // 1000 * 2
HOLD_MS = 4500  # a caption stays this long after it lands (plus reading time)
FALLBACKS = (("cuda", "int8_float16"), ("cpu", "int8"))
_OBS_MIC = re.compile(r"WASAPI: Device '([^']+)' \[\d+ Hz\] initialized \(source: Mic/Aux\)")


def obs_log_dir() -> Path:
    return Path(os.environ.get("APPDATA", str(Path.home()))) / "obs-studio" / "logs"


def resolve_mic(explicit: str | None = None, log_dir: Path | None = None) -> str | None:
    """The microphone to caption: an explicit device, else the one OBS's own
    Mic/Aux opened (its newest log says which physical device 'default' is)."""
    if explicit:
        return explicit
    logs = sorted((log_dir or obs_log_dir()).glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
    for log in logs[:3]:
        try:
            found = _OBS_MIC.findall(log.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if found:
            return found[-1]
    return None


def capture_cmd(device: str | None, file: Path | None) -> list[str]:
    exe = shutil.which("ffmpeg") or "ffmpeg"
    src = ["-re", "-i", str(file)] if file else ["-f", "dshow", "-audio_buffer_size", "50", "-i", f"audio={device}"]
    return [exe, "-hide_banner", "-loglevel", "error", *src, "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]


class Translator:
    """faster-whisper, loaded once, with the fallback chain."""

    def __init__(self, model: str, on_note: Callable[[str], None]) -> None:
        try:
            from faster_whisper import WhisperModel  # heavy import: only in the engine process
        except ImportError as exc:
            raise RuntimeError(
                'live captions need faster-whisper: pip install "navig-obs[captions]"'
            ) from exc

        self.compute = ""
        last: Exception | None = None
        for name in (model, "small"):
            for device, ctype in FALLBACKS:
                try:
                    self.model = WhisperModel(name, device=device, compute_type=ctype)
                    self.name, self.compute = name, f"{device} {ctype}"
                    # Warm up now: the first GPU calls pay kernel setup, and
                    # measured, the first live captions came 12-17 s late.
                    self.translate(b"\x00\x00" * RATE, "fr")
                    if (name, device) != (model, "cuda"):
                        on_note(f"fell back to {name} on {device}")
                    return
                except Exception as exc:  # noqa: BLE001 — try the next, report the last
                    last = exc
        raise RuntimeError(f"no caption model could load ({last})")

    def translate(self, pcm: bytes, lang: str) -> str:
        import numpy as np

        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        segs, _ = self.model.transcribe(
            audio, language=lang, task="translate", beam_size=1, vad_filter=True,
            condition_on_previous_text=False,
        )
        words = [
            s.text for s in segs
            if not tx.is_noise(s.text, no_speech_prob=s.no_speech_prob, avg_logprob=s.avg_logprob)
        ]
        return tx.clip(tx.fix(" ".join(words)))


def obs_emit(data: dict[str, Any]) -> bool:
    """One short OBS session per caption; a closed or busy OBS is a skipped line."""
    from navig_obs.engine.client import ObsClient
    from navig_obs.engine.config import resolve_target
    from navig_obs.show import actions

    t = resolve_target()
    for _ in range(3):
        try:
            with ObsClient(t.host, t.port, t.password, connect_timeout=2.0, request_timeout=4.0) as c:
                actions.emit_event(c, event_name(), data)
            return True
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "code", None) != 207:  # 207 = OBS loading a collection: wait
                return False
            time.sleep(1.0)
    return False


class Engine:
    def __init__(self, *, file: Path | None = None, emit: Callable[[dict], bool] = obs_emit,
                 translator_factory: Callable[..., Any] = Translator, once: bool = False,
                 lang: str | None = None, status_path: Path | None = None) -> None:
        self.file, self.emit, self.once = file, emit, once
        # A file run measures on its own language and status file, never the live ones.
        self.lang_override, self.status_path = lang, status_path
        self.translator_factory = translator_factory
        self.status = st.Status(state="starting", pid=os.getpid())
        self.latencies: deque[float] = deque(maxlen=50)
        self.jobs: queue.Queue = queue.Queue(maxsize=4)
        self.stop = threading.Event()
        self.lang = "fr"
        self.results: list[dict[str, Any]] = []  # --file runs: every caption + its latency

    # ── status ─────────────────────────────────────────────────────────────
    def _save(self) -> None:
        self.status.save(self.status_path)

    def note(self, msg: str) -> None:
        self.status.warnings = ([msg] + self.status.warnings)[:5]
        self._save()

    def _stats(self) -> None:
        if self.latencies:
            s = sorted(self.latencies)
            self.status.latency_median_s = round(statistics.median(s), 2)
            self.status.latency_p95_s = round(s[max(0, int(len(s) * 0.95) - 1)], 2)

    # ── the two loops ──────────────────────────────────────────────────────
    def _worker(self, tr: Any) -> None:
        while not self.stop.is_set():
            try:
                pcm, lang, ended = self.jobs.get(timeout=0.3)
            except queue.Empty:
                continue
            if lang != self.lang:
                continue  # spoken before a language switch: never shown
            try:
                line = tr.translate(pcm, lang)
            except Exception as exc:  # noqa: BLE001 — one bad phrase, keep going
                self.note(f"a phrase failed: {exc}"[:160])
                continue
            if not line or lang != self.lang:
                continue
            hold = HOLD_MS + 45 * len(line)  # reading time grows with length
            if self.emit({"text": line, "lang": lang, "holdMs": hold}):
                lat = time.monotonic() - ended
                self.latencies.append(lat)
                self.results.append({"text": line, "latency_s": round(lat, 2)})
                self.status.captions += 1
                self.status.last_caption, self.status.last_caption_at = line, time.time()
                self._stats()
                self._save()

    def run(self) -> int:
        ctl = st.Control.load()
        self.lang = self.lang_override or ctl.lang
        device = None if self.file else resolve_mic(ctl.device)
        self.status.lang, self.status.device = self.lang, str(self.file or device or "")
        self._save()
        if not self.file and not device:
            self.status.state, self.status.error = "error", "no microphone: OBS's Mic/Aux device was not found"
            self._save()
            return 2
        try:
            tr = self.translator_factory(ctl.model, self.note)
        except Exception as exc:  # noqa: BLE001
            self.status.state, self.status.error = "error", str(exc)[:240]
            self._save()
            return 3
        self.status.model, self.status.compute = tr.name, tr.compute
        worker = threading.Thread(target=self._worker, args=(tr,), daemon=True)
        worker.start()
        seg = Segmenter(frame_ms=FRAME_MS)
        rc = 0
        try:
            rc = self._listen(device, seg)
        finally:
            # Let the last phrase land before leaving (file runs measure it).
            deadline = time.monotonic() + (30 if self.file else 1)
            while not self.jobs.empty() and time.monotonic() < deadline:
                time.sleep(0.1)
            time.sleep(2.5 if self.file else 0)
            self.stop.set()
            worker.join(timeout=5)
            self.emit({"text": "", "lang": self.lang})
            self.status.state = "stopped" if rc == 0 else "error"
            self._save()
        return rc

    def _listen(self, device: str | None, seg: Segmenter) -> int:
        retry_s = 2.0
        while True:
            proc = subprocess.Popen(capture_cmd(device, self.file), stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
            self.status.state, self.status.error = "listening", ""
            self._save()
            last_beat = time.monotonic()
            try:
                while True:
                    frame = proc.stdout.read(FRAME_BYTES) if proc.stdout else b""
                    if len(frame) < FRAME_BYTES:
                        break  # ffmpeg ended: the mic vanished, or the file is done
                    now = time.monotonic()
                    if now - last_beat > 0.5:
                        last_beat = now
                        if not self._follow_control(seg):
                            return 0
                    phrase = seg.feed(frame)
                    if phrase:
                        try:
                            # Latency counts from when the speaker STOPPED, not
                            # from when the pause was long enough to be sure.
                            ended = time.monotonic() - seg.end_silence_ms / 1000
                            self.jobs.put_nowait((phrase, self.lang, ended))
                        except queue.Full:
                            self.note("falling behind: a phrase was skipped")
            finally:
                proc.kill()
                err = (proc.stderr.read().decode(errors="replace") if proc.stderr else "").strip()
            if self.file or self.once:
                return 0
            # A live mic that dropped (unplugged, taken exclusively): say so,
            # clear the screen, and try again — captions come back on their own.
            self.status.state, self.status.error = "error", f"microphone stopped: {err[-160:] or 'no audio'}"
            self._save()
            self.emit({"text": "", "lang": self.lang})
            time.sleep(retry_s)
            retry_s = min(retry_s * 2, 30.0)
            if not self._follow_control(seg):
                return 0

    def _follow_control(self, seg: Segmenter) -> bool:
        """Re-read the control file: a switch clears the screen; off ends the run."""
        self._save()  # heartbeat
        if self.file:
            return True
        ctl = st.Control.load()
        if not ctl.enabled:
            return False
        if ctl.lang != self.lang:
            self.lang = self.status.lang = ctl.lang
            seg.reset()
            self.emit({"text": "", "lang": self.lang})
            self._save()
        return True
