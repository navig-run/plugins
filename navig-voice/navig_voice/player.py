"""Sound on one chosen speaker: replies, the test chime, radio and local files.

Everything goes to the output the owner picked, never to whatever Windows calls "default".
A stream address is checked by the SDK's SSRF policy on every redirect, and ffmpeg only
ever sees bytes on standard input — it is never given an address or a playlist to follow.
"""

from __future__ import annotations

import math
import subprocess
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable, Iterable

from navig_voice.nlu import fold

RATE = 44100
AUDIO_SUFFIXES = frozenset({".mp3", ".flac", ".ogg", ".opus", ".m4a", ".wav", ".aac"})
MAX_LIBRARY_FILES = 20000
START_TIMEOUT = 12.0
RECONNECTS = 3


class StationError(RuntimeError):
    """A station that cannot be played; the message is safe to speak."""


def play_wav(path: Path, *, device: int | None, gain: float, cancel: threading.Event,
             on_level: Callable[[float], None] | None = None) -> bool:
    """Play a WAV on one device. Returns False when it was interrupted."""
    import numpy as np  # noqa: PLC0415 - optional extra
    import sounddevice as sd  # noqa: PLC0415 - optional extra

    with wave.open(str(path), "rb") as source:
        rate, channels = source.getframerate(), source.getnchannels()
        block = max(1, rate // 20)
        with sd.OutputStream(samplerate=rate, channels=channels, dtype="int16", device=device) as out:
            while data := source.readframes(block):
                if cancel.is_set():
                    out.abort()
                    return False
                samples = np.frombuffer(data, dtype="<i2").astype("float32")
                if on_level is not None:
                    on_level(min(1.0, float(np.sqrt(np.mean(samples**2))) / 6000.0))
                out.write((samples * gain).astype("int16").reshape(-1, channels))
    return True


def chime_wave(gain: float) -> Any:
    """Two notes, played twice, after a silence.

    A wireless headset or speaker drops the first moment of sound while its link wakes, so the
    silence goes first. The level was set with a listener: 10 % of full scale for half a second
    was not heard on a headset, 25 % was. It never passes 35 %.
    """
    import numpy as np  # noqa: PLC0415

    peak = min(0.35, max(0.0, gain) * 0.5)
    t = np.arange(int(RATE * 0.35)) / RATE
    edge = np.minimum(1.0, np.minimum(t, t[-1] - t) / 0.03)  # no click at either end
    pair = [np.sin(2 * math.pi * hertz * t) * edge for hertz in (659.25, 880.0)]
    gap = np.zeros(int(RATE * 0.2))
    return (np.concatenate([np.zeros(RATE), *pair, gap, *pair]) * peak).astype("float32")


def chime(*, device: int | None, gain: float, cancel: threading.Event | None = None) -> None:
    """Play the test sound: recognisable, and never loud."""
    import sounddevice as sd  # noqa: PLC0415

    tone = chime_wave(gain)
    with sd.OutputStream(samplerate=RATE, channels=1, dtype="float32", device=device) as out:
        for start in range(0, len(tone), 2205):
            if cancel is not None and cancel.is_set():
                return
            out.write(tone[start:start + 2205].reshape(-1, 1))


class MediaPlayer:
    """One background source at a time. ``duck`` keeps it quiet while someone talks."""

    def __init__(self, *, device: Callable[[], int | None], volume_limit: float = 0.5,
                 library: Iterable[str] = (), ffmpeg: str = "ffmpeg",
                 fetch: Callable[[str], Iterable[bytes]] | None = None,
                 sink: Callable[[int | None], Any] | None = None) -> None:
        self._device = device
        self._limit = volume_limit
        self._volume = 0.6
        self._library = tuple(library)
        self._ffmpeg = ffmpeg
        self._fetch = fetch or _fetch_stream
        self._sink = sink or _speaker_sink
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._ducked = threading.Event()
        self._thread: threading.Thread | None = None
        self.title = ""
        self.problem = ""

    # ── controls ─────────────────────────────────────────────────────────

    def play_radio(self, name: str, url: str) -> str:
        """Start a station; returns the problem, or "" once sound really arrived."""
        return self._start(name, lambda feed: self._pump_radio(url, feed), live=True)

    def play_file(self, path: Path) -> str:
        return self._start(path.stem, lambda feed: _pump_file(path, feed), live=False)

    def pause(self) -> None:
        self._paused.set()

    def resume(self) -> None:
        self._paused.clear()

    def duck(self, on: bool) -> None:
        (self._ducked.set if on else self._ducked.clear)()

    @property
    def volume(self) -> int:
        """Percent of the limit the owner allowed."""
        return round(self._volume * 100)

    def set_volume(self, level: float) -> None:
        self._volume = max(0.0, min(1.0, level))

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        self.title = ""

    # ── library ──────────────────────────────────────────────────────────

    def find_file(self, query: str) -> Path | None:
        """The one file under the approved folders whose name holds every spoken word."""
        words = fold(query).split()
        hits: list[Path] = []
        seen = 0
        for root_text in self._library:
            root = Path(root_text).expanduser().resolve()
            if not root.is_dir():
                continue
            for path in root.rglob("*"):
                seen += 1
                if seen > MAX_LIBRARY_FILES:
                    break
                if path.suffix.lower() not in AUDIO_SUFFIXES:
                    continue
                # A link inside the library must not lead out of it.
                if words and all(w in fold(path.stem) for w in words) and path.resolve().is_relative_to(root):
                    hits.append(path)
        return min(hits, key=lambda p: (len(p.stem), str(p))) if hits else None

    # ── playback ─────────────────────────────────────────────────────────

    def _start(self, title: str, pump: Callable[[Any], None], *, live: bool) -> str:
        self.stop()
        self._stop, self._paused = threading.Event(), threading.Event()
        self.problem = ""
        heard = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(pump, heard, live, self._stop),
                                        name="navig-voice-media", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline and self._thread.is_alive() and not heard.wait(0.05):
            pass
        if heard.is_set():
            self.title = title
            return ""
        problem = self.problem or "no sound arrived"
        self.stop()
        return problem

    def _run(self, pump: Callable[[Any], None], heard: threading.Event, live: bool,
             stop: threading.Event) -> None:
        attempts = 0
        while not stop.is_set():
            started = time.monotonic()
            self._decode(pump, heard, stop)
            if not live or stop.is_set() or not heard.is_set():
                break
            # A stream that played for a while earned its retries back.
            attempts = 1 if time.monotonic() - started > 60 else attempts + 1
            if attempts > RECONNECTS:
                self.problem = self.problem or "the station stopped sending"
                break
            stop.wait(2.0**attempts)
        if not stop.is_set():
            self.title = ""

    def _decode(self, pump: Callable[[Any], None], heard: threading.Event, stop: threading.Event) -> None:
        import numpy as np  # noqa: PLC0415

        from navig_voice.tts import spawn_kwargs  # noqa: PLC0415

        argv = [self._ffmpeg, "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "pipe",
                "-i", "pipe:0", "-vn", "-f", "s16le", "-ac", "2", "-ar", str(RATE), "pipe:1"]
        try:
            process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,  # noqa: S603
                                       stderr=subprocess.DEVNULL, **spawn_kwargs())
        except OSError:
            self.problem = "ffmpeg is not installed"
            return

        def feed() -> None:
            try:
                pump(_Feed(process.stdin, stop))
            except Exception as exc:  # noqa: BLE001 - reported, and playback ends by itself
                if not stop.is_set():
                    self.problem = _plain(exc)
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass

        feeder = threading.Thread(target=feed, name="navig-voice-feed", daemon=True)
        feeder.start()
        sink = None
        try:
            while not stop.is_set():
                if self._paused.is_set():
                    stop.wait(0.05)
                    continue
                data = process.stdout.read(RATE // 10 * 4)
                if not data:
                    break
                if sink is None:
                    sink = self._sink(self._device())
                gain = self._volume * self._limit * (0.12 if self._ducked.is_set() else 1.0)
                samples = np.frombuffer(data[:len(data) // 4 * 4], dtype="<i2").astype("float32") * gain
                sink.write(samples.astype("int16").reshape(-1, 2))
                heard.set()
        except Exception as exc:  # noqa: BLE001 - an unplugged speaker must not kill the runtime
            self.problem = _plain(exc)
        finally:
            process.kill()
            process.wait()
            if sink is not None:
                sink.close()

    def _pump_radio(self, url: str, feed: Any) -> None:
        for chunk in self._fetch(url):
            feed.write(chunk)


class _Feed:
    """ffmpeg's standard input, closed the moment playback stops."""

    def __init__(self, pipe: Any, stop: threading.Event) -> None:
        self._pipe, self._stop = pipe, stop

    def write(self, data: bytes) -> None:
        if self._stop.is_set():
            raise BrokenPipeError("stopped")
        self._pipe.write(data)


def _pump_file(path: Path, feed: _Feed) -> None:
    with open(path, "rb") as source:
        while data := source.read(65536):
            feed.write(data)


def _fetch_stream(url: str) -> Iterable[bytes]:
    from navig_sdk.ssrf import safe_get  # noqa: PLC0415

    # Named honestly: SomaFM, for one, refuses a player that claims to be a browser.
    if not url.lower().startswith(("https://", "http://")):
        raise StationError("a station needs an http or https address")
    with safe_get(url, stream=True, timeout=(8, 15), headers={"User-Agent": "NAVIG-Voice"}) as response:
        if response.status_code != 200:
            raise StationError(f"the station answered {response.status_code}")
        kind = response.headers.get("content-type", "").lower()
        if not kind.startswith(("audio/", "application/ogg", "video/mp2t", "application/octet-stream")):
            raise StationError("that address is not an audio stream")
        if "mpegurl" in kind or "scpls" in kind:
            raise StationError("that address is a playlist file; use the stream address inside it")
        yield from response.iter_content(16384)


def _speaker_sink(device: int | None) -> Any:
    import sounddevice as sd  # noqa: PLC0415

    stream = sd.OutputStream(samplerate=RATE, channels=2, dtype="int16", device=device)
    stream.start()
    return stream


def _plain(exc: BaseException) -> str:
    """A reason without the address: a station URL may carry a private token."""
    return str(exc) if isinstance(exc, StationError) else f"playback failed ({type(exc).__name__})"


__all__ = ["MediaPlayer", "chime", "play_wav"]
