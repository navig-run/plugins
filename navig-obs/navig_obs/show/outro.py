"""The outro: ending the show by cutting to its sign-off scene.

OBS's own Stop Streaming button stops the picture at once, and the always-on
encoder needs ~20 s to come back — so the platform showed its loading circle
between the show and the always-on picture. The air watcher cannot delay
OBS's Stop, so the show ends on a scene instead: cut to the show profile's
``scenes.outro`` while this PC holds the air and

1. a film burn rides in and the sign-off card's own countdown (15 s) starts —
   hold ``hold_s`` (8 s); cutting away in that window cancels the outro,
   nothing is handed back;
2. the air lease goes back to the VPS (``end_air``) while OBS stays on air —
   the map server starts warming up behind the card;
3. after ``handback_s`` (7 s) OBS stops by itself, just before the map
   server's relay connects — a short gap instead of ~20 s of loading.

Settings: navig config ``obs.show.outro`` (or ``NAVIG_OBS_SHOW_OUTRO`` as
JSON), e.g. ``{"enabled": true, "scene": "Sign-off", "hold_s": 8,
"handback_s": 7}``. On by default; a show with no outro scene has no outro.

Pure: :func:`run_outro` takes the client, the hand-back callable, a sleep and
a scene probe, so tests run instantly.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from navig_obs.show import actions
from navig_obs.show import profile as profile_mod


def outro_scene() -> str:
    """The sign-off scene (profile ``scenes.outro``); "" = no outro."""
    return profile_mod.active().text("scenes.outro")


STEP_S = 0.5  # how often the hold re-checks the scene (a cut-away cancels)


@dataclass(frozen=True)
class OutroSettings:
    enabled: bool = True
    scene: str = field(default_factory=outro_scene)
    hold_s: float = 8.0
    handback_s: float = 7.0
    burn_clip: str = "film-burn"


def _num(value: Any, default: float) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return n if 0 <= n <= 120 else default


def load_outro(raw: Any) -> OutroSettings:
    """``obs.show.outro`` (a mapping, or its JSON text) → settings. Junk → defaults."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else None
        except ValueError:
            raw = None
    if not isinstance(raw, dict):
        return OutroSettings()
    d = OutroSettings()
    enabled = raw.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in {"0", "false", "no", "off", ""}
    return OutroSettings(
        enabled=bool(enabled),
        scene=str(raw.get("scene") or d.scene),
        hold_s=_num(raw.get("hold_s"), d.hold_s),
        handback_s=_num(raw.get("handback_s"), d.handback_s),
        burn_clip=str(raw.get("burn_clip") or d.burn_clip),
    )


def program_scene(client: actions.Requester) -> str | None:
    try:
        name = client.request("GetCurrentProgramScene", {}).get("currentProgramSceneName")
    except Exception:  # noqa: BLE001
        return None
    return str(name) if name else None


def run_outro(
    client: actions.Requester,
    s: OutroSettings,
    *,
    end_air: Callable[[], None],
    on_scene: Callable[[], bool] | None = None,
    sleep: Callable[[float], None] | None = None,
    log: Callable[[str], None] = lambda _m: None,
    play_fx: Callable[[Any, str], Any] = actions.play_fx,
    same_stream: Callable[[], bool] | None = None,
) -> str:
    """Burn in, hold (a cut-away cancels), hand the air back, stop OBS.

    Returns ``"done"``, ``"cancelled"`` or ``"stopped-early"`` (OBS was
    stopped by hand before the outro reached its end). ``same_stream`` turns
    False once the broadcast the outro set out to end is over: a stream started
    after it is never touched."""
    sleep = sleep or time.sleep
    same_stream = same_stream or (lambda: True)
    on_scene = on_scene or (lambda: program_scene(client) == s.scene)
    try:
        play_fx(client, s.burn_clip)
    except Exception as exc:  # noqa: BLE001 — a missing clip is a skipped beat
        log(f"outro: no {s.burn_clip} ({exc})")
    waited = 0.0
    while waited < s.hold_s:
        sleep(STEP_S)
        waited += STEP_S
        if not on_scene():
            log("outro cancelled — the stage left the sign-off scene; the show goes on")
            return "cancelled"
    if not same_stream():
        log("outro dropped — that broadcast already ended; a new one is left alone")
        return "stopped-early"
    end_air()
    log(f"outro: the air goes back to the map — OBS stops in {s.handback_s:g} s")
    sleep(s.handback_s)
    if not same_stream():
        log("outro: that broadcast was stopped by hand — a new one is left alone")
        return "stopped-early"
    try:
        client.request("StopStream", {})
    except Exception as exc:  # noqa: BLE001 — stopped by hand meanwhile
        log(f"outro: OBS had already stopped ({exc})")
        return "stopped-early"
    log("outro done — OBS stopped; the map takes the air")
    return "done"
