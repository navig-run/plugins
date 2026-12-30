"""Scenes — named multi-device actions that work across every provider.

``~/.navig/home/scenes.yaml``::

    version: 1
    scenes:
      - name: movie
        label: Movie night
        description: Lamps down, TV on, one line spoken
        steps:
          - device: desk-lamp
            set: {brightness: 20, color: "#332244"}
          - device: living-room-tv
            power: on
          - speak: "Movie mode — enjoy."
          - delay: 1
          - scene: lights-out

A step is exactly one of: ``power`` · ``toggle`` · ``set`` · ``vacuum`` · ``speak`` ·
``delay`` · ``scene`` (nested). Running a scene goes through the same control layer as the
CLI, so every capability check and every error hint is the same one the operator sees.

*Leaving*, *Good night* and *Movie* need no file: :func:`ready_made` builds them from the
devices of this home. One saved under the same name replaces it.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import yaml

from navig_home import control, paths, speech
from navig_home.errors import NotFound, SceneError, UsageError
from navig_home.inventory import EDITING, Device, resolve, slugify

SCHEMA_VERSION = 1
STEP_ACTIONS = ("power", "toggle", "set", "vacuum", "speak", "delay", "scene")
MAX_DELAY = 60.0


@dataclass
class Step:
    action: str
    value: Any = None
    device: str = ""
    room: str = ""

    def describe(self) -> str:
        if self.action == "delay":
            return f"wait {self.value}s"
        if self.action == "speak":
            return f'say "{self.value}"'
        if self.action == "scene":
            return f"run scene {self.value!r}"
        if self.action == "set":
            return f"set {self.value}"
        if self.action == "vacuum":
            return f"vacuum {self.value}"
        if self.action == "power":
            return f"power {'on' if self.value is True else 'off'}"
        return "toggle"


@dataclass
class Scene:
    name: str
    label: str = ""
    description: str = ""
    steps: list[Step] = field(default_factory=list)
    ready_made: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label or self.name,
            "description": self.description,
            "steps": len(self.steps),
            "ready_made": self.ready_made,
        }


@dataclass
class StepResult:
    index: int
    action: str
    target: str
    ok: bool
    detail: str = ""
    error: str = ""
    hint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "action": self.action,
            "target": self.target,
            "ok": self.ok,
            "detail": self.detail,
            "error": self.error,
            "hint": self.hint,
        }


@dataclass
class RunResult:
    scene: str
    dry_run: bool
    steps: list[StepResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(step.ok for step in self.steps)

    @property
    def failures(self) -> int:
        return sum(1 for step in self.steps if not step.ok)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "scene": self.scene,
            "dry_run": self.dry_run,
            "steps": len(self.steps),
            "failures": self.failures,
            "results": [step.as_dict() for step in self.steps],
        }


# ── load / parse ─────────────────────────────────────────────────────────


def _value_text(value: Any) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value)


def parse_step(data: Any, *, scene_name: str, index: int) -> Step:
    if not isinstance(data, dict):
        raise SceneError(
            f"scene {scene_name!r} step {index}: a step must be a mapping",
            'e.g. {device: desk-lamp, set: {brightness: 20}} or {speak: "hello"}',
        )
    actions = [key for key in data if key in STEP_ACTIONS]
    if len(actions) != 1:
        raise SceneError(
            f"scene {scene_name!r} step {index}: exactly one action is required, "
            f"found {actions or 'none'}",
            f"allowed actions: {', '.join(STEP_ACTIONS)}",
        )
    action = actions[0]
    value = data[action]
    room = str(data.get("room") or "")
    if action == "delay":
        try:
            seconds = float(value)
        except (TypeError, ValueError) as exc:
            raise SceneError(f"scene {scene_name!r} step {index}: delay must be a number",
                             "e.g. delay: 1.5") from exc
        if not 0 <= seconds <= MAX_DELAY:
            raise SceneError(
                f"scene {scene_name!r} step {index}: delay must be 0–{int(MAX_DELAY)}s",
                "long waits belong in the scheduler, not a scene",
            )
        return Step(action=action, value=seconds)
    if action == "speak":
        text = str(value or "").strip()
        if not text:
            raise SceneError(f"scene {scene_name!r} step {index}: speak needs text")
        return Step(action=action, value=text, room=room)
    if action == "scene":
        nested = str(value or "").strip()
        if not nested:
            raise SceneError(f"scene {scene_name!r} step {index}: scene needs a name")
        return Step(action=action, value=nested, room=room)
    device = str(data.get("device") or "").strip()
    if not device:
        raise SceneError(
            f"scene {scene_name!r} step {index}: {action} needs a device id",
            "add `device: <inventory id>`",
        )
    if action == "power":
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered not in ("on", "off"):
                raise SceneError(f"scene {scene_name!r} step {index}: power must be on/off")
            value = lowered == "on"
        elif not isinstance(value, bool):
            raise SceneError(f"scene {scene_name!r} step {index}: power must be on/off")
    elif action == "set":
        if not isinstance(value, dict) or not value:
            raise SceneError(
                f"scene {scene_name!r} step {index}: set must be a non-empty mapping",
                'e.g. set: {brightness: 20}',
            )
    elif action == "vacuum":
        if str(value or "").strip().lower() not in control.VACUUM_ACTIONS:
            raise SceneError(
                f"scene {scene_name!r} step {index}: unknown vacuum action {value!r}",
                f"one of: {', '.join(control.VACUUM_ACTIONS)}",
            )
        value = str(value).strip().lower()
    elif action == "toggle":
        if value in (False, "false", "off", "no"):
            raise SceneError(f"scene {scene_name!r} step {index}: toggle takes no value",
                             "use power: on/off for a deterministic scene")
        value = True
    return Step(action=action, value=value, device=device, room=room)


def load(path: Path | None = None) -> list[Scene]:
    target = Path(path) if path is not None else paths.scenes_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise SceneError(f"could not read the scenes at {target}: {exc}",
                         "check the file's permissions") from exc
    if not text.strip():
        return []
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SceneError(
            f"the scenes file at {target} is not valid YAML: {str(exc)[:200]}",
            f"fix {target} by hand",
        ) from exc
    if data is None:
        return []
    if not isinstance(data, dict):
        raise SceneError(f"the scenes file at {target} must be a mapping with a scenes list")
    raw = data.get("scenes")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise SceneError(f"the scenes file at {target}: `scenes` must be a list")
    scenes: list[Scene] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise SceneError(f"scene #{index} must be a mapping")
        name = str(item.get("name") or "").strip()
        if not name:
            raise SceneError(f"scene #{index} has no name",
                             "e.g. - name: movie")
        key = name.lower()
        if key in seen:
            raise SceneError(f"duplicate scene name {name!r}",
                             "scene names must be unique (case-insensitive)")
        seen.add(key)
        raw_steps = item.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise SceneError(f"scene {name!r} has no steps",
                             "add at least one step, e.g. {device: desk-lamp, power: on}")
        steps = [parse_step(step, scene_name=name, index=position)
                 for position, step in enumerate(raw_steps, start=1)]
        scenes.append(Scene(
            name=name,
            label=str(item.get("label") or ""),
            description=str(item.get("description") or ""),
            steps=steps,
        ))
    return scenes


def ready_made(devices: Iterable[Device]) -> list[Scene]:
    """The scenes every home gets, for the devices this one has."""
    devices = list(devices)
    lights = [d for d in devices if d.kind == "light" and "power" in d.capabilities]
    screens = [d for d in devices if d.kind == "media" and "power" in d.capabilities]
    dimmable = [d for d in lights if "brightness" in d.capabilities]
    robots = [d for d in devices if d.kind == "vacuum" and "vacuum" in d.capabilities]

    def power(items: list[Device], on: bool) -> list[Step]:
        return [Step("power", on, device=item.id) for item in items]

    scenes = [
        Scene("leaving", "Leaving", "Lights and TV off, the vacuum starts",
              [*power([*lights, *screens], False),
               *(Step("vacuum", "start", device=item.id) for item in robots)]),
        Scene("good-night", "Good night", "Lights and TV off", power([*lights, *screens], False)),
        Scene("movie", "Movie", "TV on, lights low",
              [*power(screens, True),
               *(Step("set", {"power": "on", "brightness": 20}, device=item.id) for item in dimmable)]),
    ]
    for scene in scenes:
        scene.ready_made = True
    return [scene for scene in scenes if scene.steps]


def available(devices: Iterable[Device], path: Path | None = None) -> list[Scene]:
    """Your scenes, and the ready-made ones you have not replaced."""
    mine = load(path)
    names = {scene.name.lower() for scene in mine}
    return mine + [scene for scene in ready_made(devices) if scene.name not in names]


# ── changing the file ────────────────────────────────────────────────────


def _edit(name: str, entry: dict[str, Any] | None, path: Path | None) -> bool:
    """Replace, add or (``entry=None``) drop one scene, leaving the rest of the file's data
    as it is. True when a scene of that name was there."""
    target = Path(path) if path is not None else paths.scenes_path()
    with EDITING:
        load(target)  # refuses a file it cannot read, before anything is written
        try:
            data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            data = {}
        rows = data.get("scenes") or []
        at = next((index for index, row in enumerate(rows)
                   if str(row["name"]).strip().lower() == name.lower()), None)
        if entry is None and at is None:
            return False
        if entry is None:
            del rows[at]
        elif at is None:
            rows.append(entry)
        else:
            rows[at] = {**rows[at], **entry}
        data = {"version": SCHEMA_VERSION, **data, "scenes": rows}
        text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        try:
            temporary.write_text(text, encoding="utf-8", newline="\n")
            os.replace(temporary, target)
        except OSError as exc:
            raise SceneError(f"could not write the scenes at {target}: {exc}",
                             "check the directory's permissions") from exc
        finally:
            temporary.unlink(missing_ok=True)
    return at is not None


def save_scene(label: str, steps: list[dict[str, Any]], *, name: str = "",
               description: str = "", path: Path | None = None) -> Scene:
    """Add a scene, or replace the steps of the one called ``name``."""
    label, given = label.strip(), name.strip()
    if not label:
        raise SceneError("a scene needs a name")
    name = given or slugify(label, "") or label.lower()
    if not given and any(scene.name.lower() == name for scene in load(path)):
        raise SceneError(f"you already have a scene called {label}", "give it another name")
    if not steps:
        raise SceneError(f"{label} does nothing yet", "choose what at least one device does")
    parsed = [parse_step(step, scene_name=label, index=index)
              for index, step in enumerate(steps, start=1)]
    _edit(name, {"name": name, "label": label, "description": description.strip(),
                 "steps": steps}, path)
    return Scene(name, label, description.strip(), parsed)


def remove_scene(name: str, path: Path | None = None) -> None:
    """Drop a scene of yours. A ready-made one that it replaced comes back."""
    if not _edit(str(name or "").strip(), None, path):
        raise NotFound(f"you have no scene called {name!r}")


_WORD = re.compile(r"[\W_]+")


def find(scenes: Iterable[Scene], target: str) -> Scene:
    wanted = str(target or "").strip().lower()
    if not wanted:
        raise UsageError("name a scene", "list them with `navig home scene list`")
    pool = list(scenes)
    for scene in pool:
        if scene.name.lower() == wanted:
            return scene
    plain = _WORD.sub(" ", wanted)  # "good night" is good-night
    for scene in pool:
        if plain in (_WORD.sub(" ", text.lower()) for text in (scene.name, scene.label)):
            return scene
    matches = [scene for scene in pool if wanted in scene.name.lower()
               or wanted in (scene.label or "").lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise NotFound(f"no scene matches {target!r}",
                       "list them with `navig home scene list`")
    names = ", ".join(scene.name for scene in matches[:6])
    raise NotFound(f"{target!r} matches {len(matches)} scenes: {names}",
                   "use the exact scene name")


# ── execution ────────────────────────────────────────────────────────────


Executor = Callable[[Device, Step], dict[str, Any]]
Speaker = Callable[..., dict[str, Any]]


def default_executor(device: Device, step: Step) -> dict[str, Any]:
    if step.action == "power":
        return control.power(device, bool(step.value))
    if step.action == "toggle":
        return control.toggle(device)
    if step.action == "vacuum":
        return control.vacuum(device, str(step.value))
    if step.action == "set":
        pairs = [f"{key}={_value_text(value)}" for key, value in step.value.items()]
        command = control.parse_assignments(pairs)
        return control.settings(device, command)
    raise UsageError(f"the executor does not run {step.action!r} steps")


def _run(
    scene: Scene,
    devices: list[Device],
    scenes: list[Scene],
    *,
    executor: Executor,
    speaker: Speaker | None,
    dry_run: bool,
    keep_going: bool,
    sleep: Callable[[float], None],
    seen: set[str],
) -> RunResult:
    result = RunResult(scene=scene.name, dry_run=dry_run)
    for index, step in enumerate(scene.steps, start=1):
        target = step.device or step.room or scene.name
        try:
            if step.action == "delay":
                if not dry_run:
                    sleep(float(step.value))
                result.steps.append(StepResult(
                    index=index, action=step.action, target=scene.name, ok=True,
                    detail=f"would wait {step.value}s" if dry_run else f"waited {step.value}s"))
                continue
            if step.action == "speak":
                if dry_run:
                    result.steps.append(StepResult(
                        index=index, action=step.action, target=step.room or "all rooms",
                        ok=True, detail=f'would say "{step.value}"'))
                else:
                    if speaker is None:
                        raise UsageError("speech is unavailable in this run",
                                         "run the scene through `navig home scene run`")
                    speaker(text=str(step.value), room=step.room)
                    result.steps.append(StepResult(
                        index=index, action=step.action, target=step.room or "all rooms",
                        ok=True, detail=f'said "{step.value}"'))
                continue
            if step.action == "scene":
                nested_name = str(step.value)
                if nested_name.lower() in seen:
                    raise SceneError(
                        f"scene cycle: {scene.name!r} → {nested_name!r}",
                        "remove one of the nested scene steps")
                nested = find(scenes, nested_name)
                if dry_run:
                    result.steps.append(StepResult(
                        index=index, action="scene", target=nested.name, ok=True,
                        detail=f"would run {nested.name} ({len(nested.steps)} steps)"))
                    continue
                nested_result = _run(
                    nested, devices, scenes, executor=executor, speaker=speaker,
                    dry_run=dry_run, keep_going=keep_going, sleep=sleep,
                    seen=seen | {nested.name.lower()},
                )
                failures = [step for step in nested_result.steps if not step.ok]
                error = failures[0].error if failures else ""
                hint = failures[0].hint if failures else ""
                result.steps.append(StepResult(
                    index=index, action="scene", target=nested.name,
                    ok=nested_result.ok,
                    detail=f"ran {nested.name} ({len(nested.steps)} steps)",
                    error=error, hint=hint))
                if not nested_result.ok and not keep_going:
                    break
                continue
            device = resolve(step.device, devices)
            target = device.id
            if dry_run:
                result.steps.append(StepResult(
                    index=index, action=step.action, target=target, ok=True,
                    detail=f"would {step.describe()}"))
                continue
            payload = executor(device, step)
            result.steps.append(StepResult(
                index=index, action=step.action, target=target, ok=True,
                detail=str(payload.get("action") or step.describe())))
        except Exception as exc:  # noqa: BLE001 - every failure becomes a step result
            hint = getattr(exc, "hint", "")
            result.steps.append(StepResult(
                index=index, action=step.action, target=target, ok=False,
                error=str(exc), hint=hint))
            if not keep_going:
                break
    return result


def run_scene(
    scene: Scene,
    devices: list[Device],
    *,
    scenes: list[Scene] | None = None,
    executor: Executor | None = None,
    speaker: Speaker | None = None,
    dry_run: bool = False,
    keep_going: bool = False,
    sleep: Callable[[float], None] = time.sleep,
) -> RunResult:
    """Run one scene in order; a failed step stops the run unless ``keep_going``."""
    return _run(
        scene,
        devices,
        list(scenes) if scenes is not None else [scene],
        executor=executor or default_executor,
        speaker=speaker or speech.speak,
        dry_run=dry_run,
        keep_going=keep_going,
        sleep=sleep,
        seen={scene.name.lower()},
    )
