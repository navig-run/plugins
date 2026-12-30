"""The air keeper: OBS's own Start/Stop Streaming buttons drive the air lease.

`navig obs air take` hands the stream over in a careful order, but it is a
terminal command. The studio's real gesture is OBS's **Start Streaming**
button, so `navig obs air watch` (started at logon) folds OBS's stream state
into the lease instead:

* stream ``starting``/``live``/``reconnecting`` and OBS points at the show's
  ingest → take the lease (the VPS map stands down within one poll), renew it
  every ``RENEW_EVERY_S`` while it stays on air;
* stream ``off`` → give the lease back at once (the map returns);
* OBS pointed anywhere else (a personal channel, a test sink) → never touch
  the lease: the always-on picture keeps the channel.

One ingest takes one publisher, and YouTube does not refuse the second one: it
takes OBS and drops the VPS, whose relay reconnects and drops OBS back — the
picture flaps, black and "loading" (measured 2026-12-01: OBS on air at
23:07:21, the VPS relay kicked off at 23:07:30, never a clean stand-down).
So the air is held FIRST: when OBS starts while the VPS is on air, the keeper
takes the lease, stops OBS's start at once, waits ``HANDOFF_WAIT_S`` for the
VPS to step aside, then starts OBS on a free ingest. Press Start, go live
~25 s later, and nobody ever sees two encoders.

While the PC holds the air the VPS records nothing, so the keeper also keeps a
local recording: on the take it starts OBS's recording unless one is already
running, and on the give it stops only a recording it started itself.

Once per take, the first time OBS is ``live`` on the air this keeper took, it
calls ``on_air`` (the air watcher runs the go-live opening there) — never for
a foreign destination, never on a renewal, again only after the air was given
back.

When a start that this keeper leased for still dies before it ever reached
``live``, the keeper keeps the lease, waits for the VPS to stand down and
presses Start once more — once, never a loop.

Pure state machine: every side effect is an injected callable, every clock is
passed in, so the whole hand-over is testable without OBS or the network.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

_log = logging.getLogger(__name__)

ON_AIR = frozenset({"starting", "live", "reconnecting"})
END_AIR = "__end_air__"  # an internal event, never an OBS state
RENEW_EVERY_S = 30.0
RETRY_LEASE_S = 5.0  # a failed lease call is tried again this soon
START_FAIL_S = 20.0  # a start that dies this soon after we leased = the ingest was busy
HANDOFF_WAIT_S = 25.0  # the VPS stands down within one 10 s poll + the switch's 15 s cache
HANDOFF_GIVE_UP_S = 90.0  # no lease by then (the API unreachable): OBS stays off
RETRY_INGEST_S = 2.0  # OBS would not say where it streams: ask again this soon


@dataclass
class AirKeeper:
    lease: Callable[[bool], None]  # raises on failure
    is_ours: Callable[[], bool | None]  # OBS points at the show's ingest? None = unknown
    start_stream: Callable[[], None]
    # Hold-first hand-over (both or neither): stop OBS's own start, and ask
    # whether the VPS is pushing right now (None = unknown → assume it is).
    stop_stream: Callable[[], None] | None = None
    vps_on_air: Callable[[], bool | None] | None = None
    # Local recording while holding the air: is_recording() → bool | None,
    # set_recording(on). Omitted → the keeper never touches recording.
    is_recording: Callable[[], bool | None] | None = None
    set_recording: Callable[[bool], None] | None = None
    # Called once per take, on the first "live" after this keeper took the air.
    on_air: Callable[[], None] | None = None
    holds: bool = False
    _on_air_fired: bool = False
    _ending: bool = False  # the outro gave the air back; OBS stops shortly
    _we_record: bool = False
    _events: deque = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _state: str = "off"
    _took_at: float | None = None
    _reached_live: bool = False
    _retried: bool = False
    _retry_at: float | None = None
    _renew_at: float = 0.0
    _foreign: bool = False  # this run of streaming goes elsewhere
    _handoff_at: float | None = None  # OBS starts again at this instant
    _handoff_until: float = 0.0  # ...or gives up, if the lease never landed
    _swallow_off: bool = False  # the "off" our own stop causes keeps the lease
    _ask_at: float | None = None  # destination still unknown: ask again then
    _heard: str = "off"  # the last state as it arrived (ahead of the tick)
    stream_ends: int = 0  # how many streams have ended (tells one from the next)
    log: list[str] = field(default_factory=list)

    # Called from the tally thread: record only, never block it.
    def end_air(self) -> None:
        """The outro hands the air back while OBS is still on air (thread-safe:
        folded in on the next tick). The lease is given and never renewed
        again until OBS reports off."""
        with self._lock:
            self._events.append(END_AIR)

    @property
    def on_our_air(self) -> bool:
        """OBS is live on the air this keeper took (and not already ending)."""
        return self.holds and self._state == "live" and not self._foreign and not self._ending

    def on_state(self, state: str) -> None:
        with self._lock:
            if self._heard in ON_AIR and state not in ON_AIR:
                self.stream_ends += 1
            self._heard = state
            self._events.append(state)

    def release(self, now: float) -> bool:
        """The watcher is shutting down: stop our own recording (whether or not
        the lease call lands), then give the air back. False = it did not."""
        self._record(False)
        return not self.holds or self._set_lease(False, now)

    def _note(self, msg: str) -> None:
        self.log.append(msg)
        _log.info("obs-air: %s", msg)

    def _set_lease(self, hold: bool, now: float) -> bool:
        try:
            self.lease(hold)
        except Exception as exc:  # noqa: BLE001 — the keeper never dies on one call
            self._note(f"lease {'take' if hold else 'give'} failed ({exc}); retrying")
            self._renew_at = now + RETRY_LEASE_S
            return False
        was = self.holds
        self.holds = hold
        self._renew_at = now + RENEW_EVERY_S
        if hold and not was:
            self._record(True)
            if self._handoff_at is not None:
                # The VPS only learns of the lease now: it gets the full wait.
                self._handoff_at = now + HANDOFF_WAIT_S
        elif was and not hold:
            self._record(False)
            self._on_air_fired = False  # the next take gets its own opening
        return True

    def _record(self, on: bool) -> None:
        """Start a recording on the take (unless one runs); stop only ours on the give."""
        if self.set_recording is None:
            return
        try:
            if on:
                if self.is_recording is not None and self.is_recording():
                    self._note("OBS is already recording — keeping that recording")
                    return
                self.set_recording(True)
                self._we_record = True
                self._note("recording locally while this PC holds the air")
            elif self._we_record:
                self._we_record = False
                self.set_recording(False)
                self._note("local recording stopped")
        except Exception as exc:  # noqa: BLE001 — a recording problem never costs the air
            self._note(f"recording {'start' if on else 'stop'} failed ({exc})")

    def tick(self, now: float) -> None:
        """Fold the recorded states in, renew / retry / give as due, then on_air."""
        self._tick(now)
        self._maybe_on_air()

    def _maybe_on_air(self) -> None:
        if (
            self.on_air is None
            or self._on_air_fired
            or not self.holds
            or self._state != "live"
            or self._foreign
            or self._handoff_at is not None
            or self._swallow_off
            or self._retry_at is not None
            or self._ending
        ):
            return
        self._on_air_fired = True
        try:
            self.on_air()
        except Exception as exc:  # noqa: BLE001 — the opening never costs the air
            self._note(f"on-air hook failed ({exc})")

    def _tick(self, now: float) -> None:
        with self._lock:
            events = list(self._events)
            self._events.clear()
        for state in events:
            if state == END_AIR:
                self._end(now)
                continue
            self._apply(state, now)

        if self._ask_at is not None:
            if now >= self._ask_at:
                self._take(now)
            if self._ask_at is not None:
                return

        if self._handoff_at is not None:
            self._tick_handoff(now)
            return

        if self._retry_at is not None and now >= self._retry_at:
            self._retry_at = None
            self._retried = True
            self._note("the ingest was busy — the VPS has stood down, starting again")
            try:
                self.start_stream()
            except Exception as exc:  # noqa: BLE001
                self._note(f"second start failed ({exc}); giving the air back")
                self._set_lease(False, now)
            return

        if self._state in ON_AIR and not self._foreign and not self._ending:
            # Holding (renew) or still owed a take after a failed call.
            if now >= self._renew_at and self._set_lease(True, now) and self._took_at is None:
                self._took_at = now
        elif self.holds and self._retry_at is None and self._handoff_at is None and now >= self._renew_at:
            # A give that failed earlier: keep trying until it lands.
            self._set_lease(False, now)

    def _end(self, now: float) -> None:
        if self._ending or not self.holds:
            return
        self._ending = True
        self._note("the outro hands the air back to the VPS — OBS stops in a moment")
        self._set_lease(False, now)

    def _tick_handoff(self, now: float) -> None:
        if not self.holds and now >= self._renew_at:
            self._set_lease(True, now)
        if now < self._handoff_at:  # type: ignore[operator]
            return
        if not self.holds:
            if now >= self._handoff_until:
                self._handoff_at = None
                self._note("could not take the air (the lease never landed) — OBS stays off; press Start again")
                return
            self._handoff_at = now + RETRY_LEASE_S
            return
        self._handoff_at = None
        self._took_at = None  # a failure now is not a busy ingest: no second retry
        self._note("the VPS has stepped aside — OBS goes on air")
        try:
            self.start_stream()
        except Exception as exc:  # noqa: BLE001
            self._note(f"OBS would not start ({exc}); giving the air back")
            self._set_lease(False, now)

    def _begin_handoff(self, now: float) -> bool:
        """OBS started while the VPS pushes: hold the air first. False = no hand-over needed."""
        if self.stop_stream is None:
            return False
        if self._handoff_at is None:
            vps = self.vps_on_air() if self.vps_on_air is not None else None
            if vps is False:
                return False
            self._handoff_at = now + HANDOFF_WAIT_S
            self._handoff_until = now + HANDOFF_GIVE_UP_S
            self._renew_at = now  # take on this tick
            self._note(
                f"OBS goes on air — holding it back ~{int(HANDOFF_WAIT_S)} s while the VPS steps aside"
            )
        else:
            self._note("still handing over — OBS starts by itself in a moment")
        self._swallow_off = True
        try:
            self.stop_stream()
        except Exception as exc:  # noqa: BLE001 — a start we cannot stop goes on air as before
            self._note(f"could not hold OBS back ({exc}); taking the air as it starts")
            self._handoff_at = None
            self._swallow_off = False
            return False
        if not self.holds:
            self._set_lease(True, now)
        return True

    def _take(self, now: float) -> None:
        """OBS started streaming: take the air, but only for the show's ingest."""
        ours = self.is_ours()
        # Already holding (or handing over) means the ingest was confirmed before.
        owed = self.holds or self._handoff_at is not None or self._retry_at is not None
        if ours is None and not owed:
            if self._ask_at is None:
                self._note("OBS would not say where it streams — the air stays with the VPS until it does")
            self._ask_at = now + RETRY_INGEST_S
            return
        self._ask_at = None
        self._foreign = ours is False
        if self._foreign:
            self._note("OBS streams somewhere else — the always-on picture keeps the air")
            return
        if self._retry_at is not None:
            # Started again (by the owner) while we waited: that IS the retry.
            self._retry_at = None
            self._retried = True
        if self._handoff_at is not None:
            # Started again while we wait: hold it back again.
            self._begin_handoff(now)
            return
        if not self.holds and self._begin_handoff(now):
            return
        if not self.holds:
            self._took_at = None
            self._note("OBS goes on air — taking the air from the VPS")
            # Taken here, not at the end of the tick: a stop queued in the same
            # batch must see that we hold the air, or the busy-ingest retry is lost.
            if self._set_lease(True, now):
                self._took_at = now

    def _apply(self, state: str, now: float) -> None:
        was_on = self._state in ON_AIR
        self._state = state
        if state in ON_AIR:
            if not was_on:
                self._reached_live = False
                self._take(now)
            if state == "live":
                self._reached_live = True
            return

        # off / rec
        if not was_on:
            return
        if self._ask_at is not None:
            self._ask_at = None  # ended before we learned where it went: nothing taken
            return
        if self._ending:
            # The outro already gave the air back; OBS has now stopped.
            self._ending = False
            self._took_at = None
            self._retried = False
            if self.holds:  # a give that failed: keep it going
                self._set_lease(False, now)
            return
        if self._swallow_off:
            # Our own stop during the hand-over: the lease stays, OBS restarts.
            self._swallow_off = False
            return
        if self._foreign:
            self._foreign = False
            return
        fast_fail = (
            self.holds
            and not self._reached_live
            and not self._retried
            and self._took_at is not None
            and now - self._took_at < START_FAIL_S
        )
        if fast_fail:
            self._retry_at = self._took_at + HANDOFF_WAIT_S  # type: ignore[operator]
            self._note("OBS's first connect failed while the VPS still pushed — waiting to retry once")
            return
        self._retried = False
        self._took_at = None
        if self.holds:
            self._note("OBS stopped streaming — the air goes back to the VPS")
            self._set_lease(False, now)
