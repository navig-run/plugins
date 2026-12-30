"""The go-live opening: signal lost → the opening title → back to the owner's scene.

When this PC takes the show's public stream from the always-on encoder ("the
injection"), the air watcher runs a short opening the moment OBS is live. The
scene names come from the show profile (``scenes.*``):

1. remember the program scene the owner set up;
2. cut to ``scenes.signalLost``, flash the ``static-burst`` fx clip and tell
   the overlay (the ``events.fx`` page event ``{"kind": "noise", "ms": …}``)
   — hold ~3 s;
3. cut to ``scenes.openingTitle`` — hold ~6 s;
4. flash ``film-burn``, wait ~0.6 s, cut back to the remembered scene.

Rules:

* the remembered scene is one of ``scenes.neverLeave`` (an emergency cut, an
  offline plate) → nothing runs at all;
* the remembered scene is one of the opening's own scenes, or unknown → it
  ends on ``scenes.openingFallback``;
* a scene the loaded collection lacks is skipped, never an error; a missing
  fx clip is a skipped beat;
* the owner moving the stage mid-opening ends it: their call.

Settings: navig config ``obs.show.opening`` (or ``NAVIG_OBS_SHOW_OPENING`` as
JSON), e.g. ``{"enabled": true, "signal_lost_s": 3, "title_s": 6,
"end_scene": null}``. On by default; ``end_scene`` forces where it ends.

Pure: :func:`plan_opening` decides, :func:`run_opening` performs with an
injected client, sleep and fx player, so tests run instantly.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from navig_obs.show import actions
from navig_obs.show import profile as profile_mod
from navig_obs.show.frames import never_leave


def _scene(key: str) -> Callable[[], str]:
    return lambda: profile_mod.active().text(f"scenes.{key}")


def fx_event() -> str:
    """The page event that tells the overlay about an fx beat (``events.fx``)."""
    return profile_mod.active().event("fx")


@dataclass(frozen=True)
class OpeningSettings:
    enabled: bool = True
    signal_lost_s: float = 3.0
    title_s: float = 6.0
    burn_s: float = 0.6
    end_scene: str | None = None
    signal_lost_scene: str = field(default_factory=_scene("signalLost"))
    title_scene: str = field(default_factory=_scene("openingTitle"))
    fallback_scene: str = field(default_factory=_scene("openingFallback"))
    noise_clip: str = "static-burst"
    burn_clip: str = "film-burn"
    outro_scene: str = ""  # landing there would end the show (see clear_of_outro)


def clear_of_outro(s: OpeningSettings, outro: Any) -> OpeningSettings:
    """The opening never ends on the sign-off scene: after a show that ended
    through the outro OBS still sits there, and cutting back to it on air would
    run the outro again and stop the new broadcast."""
    return replace(s, outro_scene=outro.scene if outro.enabled else "")


def _num(value: Any, default: float) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return n if n >= 0 else default


def load_opening(raw: Any) -> OpeningSettings:
    """``obs.show.opening`` (a mapping, or its JSON text) → settings. Junk → defaults."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else None
        except ValueError:
            raw = None
    if not isinstance(raw, dict):
        return OpeningSettings()
    d = OpeningSettings()
    enabled = raw.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in {"0", "false", "no", "off", ""}
    end = raw.get("end_scene")
    return OpeningSettings(
        enabled=bool(enabled),
        signal_lost_s=_num(raw.get("signal_lost_s"), d.signal_lost_s),
        title_s=_num(raw.get("title_s"), d.title_s),
        burn_s=_num(raw.get("burn_s"), d.burn_s),
        end_scene=str(end).strip() or None if end else None,
        signal_lost_scene=str(raw.get("signal_lost_scene") or d.signal_lost_scene),
        title_scene=str(raw.get("title_scene") or d.title_scene),
        fallback_scene=str(raw.get("fallback_scene") or d.fallback_scene),
        noise_clip=str(raw.get("noise_clip") or d.noise_clip),
        burn_clip=str(raw.get("burn_clip") or d.burn_clip),
    )


@dataclass(frozen=True)
class Step:
    kind: str  # scene | fx | event | wait
    arg: Any
    data: Any = None

    def describe(self) -> str:
        if self.kind == "scene":
            return f"cut to '{self.arg}'"
        if self.kind == "fx":
            return f"fx {self.arg}"
        if self.kind == "event":
            return f"overlay event {self.arg} {json.dumps(self.data, ensure_ascii=False)}"
        return f"hold {self.arg:g} s"


def plan_opening(
    current: str | None, scenes: Iterable[str] | None, s: OpeningSettings
) -> list[Step]:
    """The steps for this stage. ``scenes`` None = unknown (assume all exist)."""
    if not s.enabled or (current and current in never_leave()):
        return []
    have = None if scenes is None else set(scenes)

    def exists(name: str | None) -> bool:
        return bool(name) and (have is None or name in have)

    steps: list[Step] = []
    left = False
    if exists(s.signal_lost_scene):
        steps.append(Step("scene", s.signal_lost_scene))
        left = True
    steps.append(Step("fx", s.noise_clip))
    steps.append(Step("event", fx_event(), {"kind": "noise", "ms": int(s.signal_lost_s * 1000)}))
    if left:
        steps.append(Step("wait", s.signal_lost_s))
    if exists(s.title_scene):
        steps.append(Step("scene", s.title_scene))
        steps.append(Step("wait", s.title_s))
        left = True
    if not left:
        return steps  # never left the owner's scene: nothing to come back from

    own = {s.signal_lost_scene, s.title_scene}
    end: str | None = next(
        (
            name
            for name in (s.end_scene, None if current in own else current, s.fallback_scene)
            if name != s.outro_scene and exists(name)
        ),
        None,
    )
    steps.append(Step("fx", s.burn_clip))
    steps.append(Step("wait", s.burn_s))
    if end:
        steps.append(Step("scene", end))
    return steps


def read_stage(client: actions.Requester) -> tuple[str | None, list[str] | None]:
    """(program scene, scene names) — either None when OBS will not say."""
    current = _program(client)  # unknown ends on the fallback scene
    try:
        names = [
            str(x.get("sceneName"))
            for x in client.request("GetSceneList", {}).get("scenes") or []
            if x.get("sceneName")
        ]
    except Exception:  # noqa: BLE001
        names = None
    return current, names


def run_opening(
    client: actions.Requester,
    s: OpeningSettings,
    *,
    sleep: Callable[[float], None] | None = None,
    log: Callable[[str], None] = lambda _m: None,
    play_fx: Callable[[Any, str], Any] = actions.play_fx,
) -> list[Step]:
    """Read the stage, plan, perform. Returns the steps performed. Never raises
    for one failed beat; stops if the owner moves the stage meanwhile."""
    sleep = sleep or time.sleep
    current, scenes = read_stage(client)
    steps = plan_opening(current, scenes, s)
    if not steps:
        log(
            "opening skipped — " + ("off in obs.show.opening" if not s.enabled else f"'{current}' is never left")
        )
        return []
    done: list[Step] = []
    ours: str | None = None  # the scene the opening last cut to
    for step in steps:
        # Before every beat that shows, not only the cuts: an effect fired after
        # an emergency cut would play over the owner's scene.
        if step.kind != "wait" and ours is not None:
            now = _program(client)
            if now is not None and now != ours:
                log(f"opening stopped — the stage moved to '{now}' (the owner's call)")
                return done
        try:
            if step.kind == "scene":
                client.request("SetCurrentProgramScene", {"sceneName": step.arg})
                ours = step.arg
            elif step.kind == "fx":
                play_fx(client, step.arg)
            elif step.kind == "event":
                actions.emit_event(client, step.arg, step.data)
            else:
                sleep(float(step.arg))
        except Exception as exc:  # noqa: BLE001 — one beat never ends the opening
            log(f"opening: {step.describe()} skipped ({exc})")
            continue
        done.append(step)
    return done


def _program(client: actions.Requester) -> str | None:
    try:
        name = client.request("GetCurrentProgramScene", {}).get("currentProgramSceneName")
    except Exception:  # noqa: BLE001
        return None
    return str(name) if name else None
