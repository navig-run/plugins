"""The tally: what OBS is REALLY doing, for everyone who needs to know.

One persistent obs-websocket connection subscribed to output and scene events
(never a poll — a connect per second would also write two lines per second into
OBS's own log). Every change becomes:

* ``~/.navig/obs-show/tally.json`` — read by the desk light (``navig obs tally``)
  and the show dock. Rewritten every ``HEARTBEAT_S`` too, so a reader can tell
  a quiet tally from a dead one.
* a tally page event (show profile ``events.tally``) ``{state}`` to every browser source — the overlay's
  dot and "ON AIR" word follow it, so a recording or a rehearsal never shows a
  lie. Re-sent after each scene change: a scene's overlay restarts when it goes
  on air and would otherwise not know.

States, in order of precedence: ``live`` (streaming) · ``reconnecting`` ·
``starting`` · ``rec`` (recording only) · ``off``. Stopping a stream counts as
``live`` until OBS says it stopped — still on air until then.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from navig_obs.engine.client import EVENT_TOPICS
from navig_obs.engine.errors import ObsAuthError, ObsConnectionError, ObsRequestError

_log = logging.getLogger(__name__)



def event_name() -> str:
    """The tally page event (show profile ``events.tally``)."""
    from navig_obs.show import profile as profile_mod

    return profile_mod.active().event("tally")

STATES = ("live", "reconnecting", "starting", "rec", "off")
HEARTBEAT_S = 10.0
STALE_S = 3 * HEARTBEAT_S  # a reader treats an older file as "no tally"
SCENE_RESEND_S = 1.5  # the new scene's overlay needs a moment to load
_SUBSCRIPTIONS = EVENT_TOPICS["outputs"] | EVENT_TOPICS["scenes"]
_ERRORS = (ObsAuthError, ObsConnectionError, ObsRequestError, OSError)

# obs-websocket output states -> the stream half of the tally
_STREAM = {
    "OBS_WEBSOCKET_OUTPUT_STARTING": "starting",
    "OBS_WEBSOCKET_OUTPUT_STARTED": "live",
    "OBS_WEBSOCKET_OUTPUT_RECONNECTING": "reconnecting",
    "OBS_WEBSOCKET_OUTPUT_RECONNECTED": "live",
    "OBS_WEBSOCKET_OUTPUT_STOPPING": "live",
    "OBS_WEBSOCKET_OUTPUT_STOPPED": "off",
}


def tally_path() -> Path:
    from navig_obs.show.settings import state_dir

    return state_dir() / "tally.json"


@dataclass
class Tally:
    """Pure state: fed status snapshots and events, answers one word."""

    stream: str = "off"  # off | starting | live | reconnecting
    record: bool = False
    obs: bool = False  # connected to OBS at all

    @property
    def state(self) -> str:
        if not self.obs:
            return "off"
        if self.stream in ("live", "reconnecting", "starting"):
            return self.stream
        return "rec" if self.record else "off"

    def seed(self, stream_status: dict[str, Any], record_status: dict[str, Any]) -> None:
        self.obs = True
        if stream_status.get("outputReconnecting"):
            self.stream = "reconnecting"
        elif stream_status.get("outputActive"):
            self.stream = "live"
        else:
            self.stream = "off"
        self.record = bool(record_status.get("outputActive"))

    def apply(self, event: dict[str, Any]) -> bool:
        """Fold one OBS event in; True when the visible state changed."""
        before = self.state
        kind = event.get("eventType")
        data = event.get("eventData") or {}
        if kind == "StreamStateChanged":
            self.stream = _STREAM.get(str(data.get("outputState")), self.stream)
        elif kind == "RecordStateChanged":
            st = str(data.get("outputState"))
            if st in ("OBS_WEBSOCKET_OUTPUT_STARTED", "OBS_WEBSOCKET_OUTPUT_RESUMED"):
                self.record = True
            elif st == "OBS_WEBSOCKET_OUTPUT_STOPPED":
                self.record = False
        return self.state != before

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        return {"state": self.state, "stream": self.stream, "record": self.record,
                "obs": self.obs, "at": now if now is not None else time.time()}


def write_state(snap: dict[str, Any], path: Path | None = None) -> None:
    p = path or tally_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap), encoding="utf-8")
    tmp.replace(p)


def read_state(path: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """The last tally, with ``stale`` set when its writer stopped beating."""
    p = path or tally_path()
    try:
        snap = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": "off", "obs": False, "stale": True, "at": 0}
    if snap.get("state") not in STATES:
        snap["state"] = "off"
    age = (now if now is not None else time.time()) - float(snap.get("at") or 0)
    snap["stale"] = age > STALE_S
    return snap


class TallyWatch:
    """The background thread that keeps a :class:`Tally` true.

    ``on_change(state)`` runs on every visible change and ``on_scene()`` after
    every program-scene switch — both in the watcher's thread; callers hop to
    their own loop. OBS closed = state ``off`` (you cannot be on air without
    it), retried with backoff.
    """

    def __init__(self, client_factory: Callable[[], Any], *,
                 on_change: Callable[[str], None], on_scene: Callable[[], None],
                 path: Path | None = None) -> None:
        self._factory = client_factory
        self._on_change = on_change
        self._on_scene = on_scene
        self._path = path
        self.tally = Tally()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="obs-tally", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _publish(self, changed: bool) -> None:
        try:
            write_state(self.tally.snapshot(), self._path)
        except OSError as exc:
            _log.debug("obs-tally: state file not written (%s)", exc)
        if changed:
            try:
                self._on_change(self.tally.state)
            except Exception:  # noqa: BLE001 — a listener never kills the watch
                _log.exception("obs-tally: on_change failed")

    def _run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            client = None
            try:
                client = self._factory()
                client.connect(event_subscriptions=_SUBSCRIPTIONS)
                self.tally.seed(client.request("GetStreamStatus") or {},
                                client.request("GetRecordStatus") or {})
                # Always announced on (re)connect: pages loaded meanwhile wait for it.
                self._publish(changed=True)
                backoff = 2.0
                beat = time.monotonic() + HEARTBEAT_S
                while not self._stop.is_set():
                    ev = client.stream_events(deadline=beat)
                    if ev is None:
                        self._publish(changed=False)
                        beat = time.monotonic() + HEARTBEAT_S
                        continue
                    if ev.get("eventType") == "CurrentProgramSceneChanged":
                        self._on_scene()
                    elif ev.get("eventType") == "ExitStarted":
                        break
                    elif self.tally.apply(ev):
                        self._publish(changed=True)
            except _ERRORS as exc:
                _log.debug("obs-tally: %s", exc)
            finally:
                if client is not None:
                    try:
                        client.close()
                    except Exception:  # noqa: BLE001
                        pass
            if self._stop.is_set():
                break
            if self.tally.obs:
                self.tally.obs = False
                self._publish(changed=True)
            else:
                self._publish(changed=False)
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 30.0)
