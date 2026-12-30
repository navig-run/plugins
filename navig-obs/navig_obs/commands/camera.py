"""`navig obs camera` — the webcam's look: locked, repeatable, one command.

    navig obs camera status              every control: value, auto/manual, range
    navig obs camera lock                freeze white balance + focus where auto put them
    navig obs camera auto                hand white balance + focus back to the camera
    navig obs camera preset studio       neutral | studio | lowlight | factory
    navig obs camera restore             undo the last preset / lock / set
    navig obs camera set sharpness 35    one control (a number, or "auto")
    navig obs camera grade on            the grade colour filter in OBS (on | off; its
                                         name is the show profile's camera.gradeFilter)

Camera controls go to the camera itself (works while OBS streams; the
vendor's controller app can overwrite them). The grade is an OBS filter on the
camera source — it fixes what the camera cannot: a camera's white balance only
moves warm↔cool, so a GREEN cast (an LED strip under the screens) is taken out
here, with a touch of magenta.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from navig_obs.commands._common import console, emit, fail, ok

camera_app = typer.Typer(
    name="camera",
    help="The webcam's own controls and the OBS colour grade: presets, lock, restore.",
    no_args_is_help=True,
)

CAMERA_SOURCE = "Camera 1"


def filter_names() -> tuple[str, str]:
    """(grade, sharpen) filter names on the camera source (profile ``camera.*``)."""
    from navig_obs.show import profile as profile_mod

    prof = profile_mod.active()
    return prof.text("camera.gradeFilter"), prof.text("camera.sharpenFilter")


# Camera-side presets. `lock` = freeze white balance + focus at what auto chose
# right now (it judged THIS room; a fixed Kelvin guessed from here would not).
PRESETS: dict[str, dict] = {
    "neutral": {"brightness": 50, "contrast": 50, "saturation": 50, "sharpness": 40, "lock": True},
    "studio": {"brightness": 54, "contrast": 56, "saturation": 46, "sharpness": 35, "lock": True},
    "lowlight": {"brightness": 64, "contrast": 48, "saturation": 44, "sharpness": 30, "lock": False},
    "factory": {"default": True},
}

# The OBS grade (color_filter_v2). color_multiply is 0xAABBGGRR: green pulled
# to 95 % takes the LED's cast out; a faint blue lift in the shadows is the
# teal of the brand, kept away from skin by staying under the mid-tones.
GRADE = {
    "gamma": -0.04,
    "contrast": 0.14,
    "brightness": 0.01,
    "saturation": -0.06,
    "hue_shift": 0.0,
    "opacity": 1.0,
    "color_multiply": 0xFFFFF2FF,
    "color_add": 0xFF020100,
}
SHARPEN = {"sharpness": 0.06}


def _state_file() -> Path:
    from navig_obs.show.settings import state_dir

    return state_dir() / "camera-previous.json"


def _cam(name: str | None):
    from navig_obs.camera.uvc import Camera, CameraError

    try:
        return Camera(name or "Insta360") if name is None else Camera(name)
    except CameraError:
        if name is None:
            return Camera(None)  # the first real camera
        raise


def _save_previous(cam) -> None:
    snap = {k: c.as_dict() for k, c in cam.read_all().items()}
    p = _state_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"camera": cam.name, "controls": snap}, indent=1), encoding="utf-8")


def _render_status(d: dict) -> None:
    console.print(f"[bold]{d['camera']}[/bold]")
    for name, c in d["controls"].items():
        mode = "[cyan]auto[/cyan]" if c["auto"] else "manual"
        console.print(f"  {name:<14} {c['value']:>6}  {mode:<16} [dim]{c['min']}..{c['max']} (default {c['default']})[/dim]")


def _snapshot(cam) -> dict:
    return {"camera": cam.name, "controls": {k: c.as_dict() for k, c in cam.read_all().items()}}


CameraOpt = Annotated[str | None, typer.Option("--camera", help="Camera name (substring). Default: the Insta360, else the first real camera.")]


def _guard(fn):
    from navig_obs.camera.uvc import CameraError

    try:
        return fn()
    except CameraError as exc:
        fail(str(exc))


@camera_app.command("status")
def camera_status(camera: CameraOpt = None, as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Every control the camera exposes: value, auto/manual, range."""
    emit(_guard(lambda: _snapshot(_cam(camera))), _render_status, as_json=as_json)


def lock(cam) -> list[str]:
    done = []
    for name in ("white_balance", "focus"):
        c = cam.read(name)
        if c is not None and c.auto:
            cam.write(name, c.value)  # manual, at exactly what auto chose
            done.append(f"{name} {c.value}")
    return done


def preset_name(name: str) -> str:
    """A preset's current name (an older release's name answers too)."""
    from navig_obs.show import _legacy

    return _legacy.CAMERA_PRESETS.get(name, name)


def apply_preset(cam, name: str) -> list[str]:
    spec = PRESETS[preset_name(name)]
    changed = []
    if spec.get("default"):
        for cname, c in cam.read_all().items():
            if c.can_auto:
                cam.write(cname, auto=True)
                changed.append(f"{cname} auto")
            elif c.value != c.default and cname not in ("pan", "tilt", "roll", "zoom"):
                cam.write(cname, c.default)
                changed.append(f"{cname} {c.default}")
        return changed
    for cname in ("brightness", "contrast", "saturation", "sharpness"):
        if cname in spec and cam.read(cname) is not None:
            cam.write(cname, spec[cname])
            changed.append(f"{cname} {spec[cname]}")
    if spec.get("lock"):
        changed += lock(cam)
    else:
        for cname in ("white_balance", "focus"):
            c = cam.read(cname)
            if c is not None and c.can_auto and not c.auto:
                cam.write(cname, auto=True)
                changed.append(f"{cname} auto")
    return changed


@camera_app.command("preset")
def camera_preset(
    name: Annotated[str, typer.Argument(help="neutral | studio | lowlight | factory")],
    camera: CameraOpt = None,
) -> None:
    """Apply a look (the previous values are kept for `restore`)."""
    if preset_name(name) not in PRESETS:
        fail(f"preset must be one of: {', '.join(PRESETS)}", code=2)

    def run():
        cam = _cam(camera)
        _save_previous(cam)
        return apply_preset(cam, name)

    changed = _guard(run)
    ok(f"camera preset {name}: " + (", ".join(changed) or "nothing to change"))


@camera_app.command("lock")
def camera_lock(camera: CameraOpt = None) -> None:
    """Freeze white balance and focus where auto put them (no drifting, no hunting)."""
    def run():
        cam = _cam(camera)
        _save_previous(cam)
        return lock(cam)

    done = _guard(run)
    ok("locked: " + (", ".join(done) or "already manual"))


@camera_app.command("auto")
def camera_auto(camera: CameraOpt = None) -> None:
    """Give white balance and focus back to the camera."""
    def run():
        cam = _cam(camera)
        _save_previous(cam)
        out = []
        for n in ("white_balance", "focus"):
            c = cam.read(n)
            if c is not None and c.can_auto:
                cam.write(n, auto=True)
                out.append(n)
        return out

    ok("auto: " + ", ".join(_guard(run)))


@camera_app.command("set")
def camera_set(
    control: Annotated[str, typer.Argument(help="brightness, contrast, saturation, sharpness, white_balance, focus, zoom, …")],
    value: Annotated[str, typer.Argument(help='a number, or "auto"')],
    camera: CameraOpt = None,
) -> None:
    """One control: a value (manual) or `auto`."""
    def run():
        cam = _cam(camera)
        _save_previous(cam)
        if value.lower() == "auto":
            return cam.write(control, auto=True)
        try:
            v = int(float(value))
        except ValueError:
            fail(f"value must be a number or 'auto', not {value!r}", code=2)
        return cam.write(control, v)

    c = _guard(run)
    ok(f"{control} = {c.value} ({'auto' if c.auto else 'manual'})")


@camera_app.command("restore")
def camera_restore(camera: CameraOpt = None) -> None:
    """Put back the values saved before the last preset / lock / set."""
    p = _state_file()
    if not p.is_file():
        fail("nothing to restore yet")
    saved = json.loads(p.read_text(encoding="utf-8"))["controls"]

    def run():
        cam = _cam(camera)
        for name, c in saved.items():
            try:
                if c["auto"]:
                    cam.write(name, auto=True)
                else:
                    cam.write(name, c["value"])
            except Exception:  # noqa: BLE001 — restore what can be restored
                continue
        return len(saved)

    n = _guard(run)
    ok(f"restored {n} controls")


# The effect chain a show's OBS pack puts on Camera 1, every filter off.
FX = {"vhs": "FX · VHS", "vcr": "FX · VCR", "crt": "FX · CRT", "glitch": "FX · Glitch",
      "mono": "FX · Mono", "chroma": "FX · Chroma key"}


@camera_app.command("fx")
def camera_fx(
    name: Annotated[str, typer.Argument(help="vhs | vcr | crt | glitch | mono | chroma | list | off")] = "list",
    state: Annotated[str, typer.Argument(help="on | off")] = "on",
    source: Annotated[str, typer.Option("--source")] = CAMERA_SOURCE,
) -> None:
    """Camera effects: `fx vhs on`, `fx glitch off`, `fx off` (all), `fx list`."""
    from navig_obs.show.bridge import _default_client

    if name not in (*FX, "list", "off") or state not in ("on", "off"):
        fail(f"effects: {', '.join(FX)} (on|off), or list / off", code=2)
    c = _default_client()
    try:
        c.connect()
        have = {f["filterName"]: f.get("filterEnabled")
                for f in c.request("GetSourceFilterList", {"sourceName": source})["filters"]}
        if name == "list":
            for key, fname in FX.items():
                mark = "missing" if fname not in have else ("on" if have[fname] else "off")
                console.print(f"  {key:7} {mark}")
            return
        targets = list(FX.values()) if name == "off" else [FX[name]]
        turn_on = name != "off" and state == "on"
        missing = [t for t in targets if t not in have]
        if name != "off" and missing:
            fail(f"'{FX[name]}' is not on {source} — reinstall the show's OBS pack")
        for fname in targets:
            if fname in have:
                c.request("SetSourceFilterEnabled", {"sourceName": source, "filterName": fname,
                                                     "filterEnabled": turn_on})
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        fail(f"OBS is not reachable ({exc})")
    finally:
        c.close()
    ok("all camera effects off" if name == "off" else f"{FX[name]} {'on' if turn_on else 'off'}")


@camera_app.command("grade")
def camera_grade(
    state: Annotated[str, typer.Argument(help="on | off")] = "on",
    source: Annotated[str, typer.Option("--source")] = CAMERA_SOURCE,
) -> None:
    """The show's colour grade + a light sharpen on the camera source in OBS."""
    if state not in ("on", "off"):
        fail("on | off", code=2)
    from navig_obs.engine.errors import ObsRequestError
    from navig_obs.show.bridge import _default_client

    c = _default_client()
    try:
        c.connect()
        existing = {f["filterName"] for f in c.request("GetSourceFilterList", {"sourceName": source})["filters"]}
        grade_filter, sharpen_filter = filter_names()
        for fname, kind, settings in ((grade_filter, "color_filter_v2", GRADE),
                                      (sharpen_filter, "sharpness_filter_v2", SHARPEN)):
            if fname not in existing:
                c.request("CreateSourceFilter", {"sourceName": source, "filterName": fname,
                                                 "filterKind": kind, "filterSettings": settings})
            else:
                c.request("SetSourceFilterSettings", {"sourceName": source, "filterName": fname,
                                                      "filterSettings": settings, "overlay": True})
            c.request("SetSourceFilterEnabled", {"sourceName": source, "filterName": fname,
                                                 "filterEnabled": state == "on"})
    except ObsRequestError as exc:
        fail(f"OBS refused: {exc}")
    except Exception as exc:  # noqa: BLE001
        fail(f"OBS is not reachable ({exc})")
    finally:
        c.close()
    ok(f"grade {state} on '{source}'")


# ── day / night: one word, the whole look for the light you have now ─────────
# NIGHT = the room lit only by the screens and the green LED strip: the camera
# lifts brightness, and the grade pulls the green cast out. DAY = a lamp on:
# brightness back to neutral and a NEUTRAL grade — the night grade's green
# pull on warm lamp light is what turned the picture orange.
MODES = {
    "night": {"camera": {"brightness": 60, "contrast": 54, "saturation": 46, "sharpness": 35},
              "grade": GRADE},
    "day": {"camera": {"brightness": 50, "contrast": 52, "saturation": 50, "sharpness": 35},
            "grade": {**GRADE, "contrast": 0.08, "gamma": 0.0, "saturation": 0.0,
                      "color_multiply": 0xFFFFFFFF, "color_add": 0xFF000000}},
}
SETTLE_S = 3.0  # how long auto white balance / focus need to judge the room


def relock(cam, settle_s: float = SETTLE_S, sleep=None) -> list[str]:
    """Let the camera re-judge the light (auto for a moment), then lock it there."""
    import time

    sleep = sleep or time.sleep
    names = [n for n in ("white_balance", "focus") if (c := cam.read(n)) is not None and c.can_auto]
    for n in names:
        cam.write(n, auto=True)
    sleep(settle_s)
    return lock(cam)


def apply_grade(settings: dict, source: str = CAMERA_SOURCE) -> str:
    """Set the grade filters' values on the camera source (creating them if
    needed). Returns "" on success, else why OBS was skipped."""
    from navig_obs.show.bridge import _default_client

    c = _default_client()
    try:
        c.connect()
        existing = {f["filterName"] for f in c.request("GetSourceFilterList", {"sourceName": source})["filters"]}
        grade_filter, sharpen_filter = filter_names()
        for fname, kind, values in ((grade_filter, "color_filter_v2", settings),
                                    (sharpen_filter, "sharpness_filter_v2", SHARPEN)):
            if fname not in existing:
                c.request("CreateSourceFilter", {"sourceName": source, "filterName": fname,
                                                 "filterKind": kind, "filterSettings": values})
            else:
                c.request("SetSourceFilterSettings", {"sourceName": source, "filterName": fname,
                                                      "filterSettings": values, "overlay": True})
            c.request("SetSourceFilterEnabled", {"sourceName": source, "filterName": fname,
                                                 "filterEnabled": True})
        return ""
    except Exception as exc:  # noqa: BLE001 — the camera half still counts
        return f"OBS skipped ({exc})"
    finally:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


@camera_app.command("mode")
def camera_mode(
    mode: Annotated[str, typer.Argument(help="day (a lamp on) | night (screens only)")],
    camera: CameraOpt = None,
) -> None:
    """Switch the whole look for the light you have now: camera + grade.

    The white balance and focus are re-measured in THIS light (a few seconds on
    auto) and locked there, so turning a lamp on or off never leaves the
    picture orange or green."""
    if mode not in MODES:
        fail("mode must be day or night", code=2)
    spec = MODES[mode]

    def run():
        cam = _cam(camera)
        _save_previous(cam)
        for n, v in spec["camera"].items():
            if cam.read(n) is not None:
                cam.write(n, v)
        return relock(cam)

    console.print(f"[dim]measuring the light for {SETTLE_S:.0f} s — stay in frame…[/dim]")
    locked = _guard(run)
    why = apply_grade(spec["grade"])
    ok(f"camera {mode}: " + ", ".join(locked or ["already locked"])
       + (f" · grade {mode}" if not why else f" · {why}"))
