"""The wake-up — one timeline that turns the room into a sunrise, then speaks.

``~/.navig/home/wake.yaml``::

    version: 1
    name: Morning
    times: ["07:00"]
    weekdays: [mon, tue, wed, thu, fri]
    ramp_minutes: 20
    brightness: 80
    color: "#ffd9a0"            # or color_temp: 2700
    phrase: "Good morning"
    brief: false                # true → `navig debrief`; or an explicit command
    devices: [desk-lamp, bedside-lamp]
    somneo: wake-light          # optional Philips Somneo (device id)
    somneo_alarm: alarm0        # optional slot to program instead of a software ramp
    room: bedroom               # optional speech room

The run reuses the same layers as every other command: brightness/colour through the
control vocabulary (so every provider answers identically), speech through
``speech.speak`` (HA TTS → notify → Telegram), and the Somneo's own sunrise curve through
its provider. Nothing is duplicated and nothing is faked: an optional piece that is not
available is reported as skipped, never as done.
"""

from __future__ import annotations

import datetime
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from navig_home import control, paths, providers, speech
from navig_home.errors import HomeError, NotConfigured, UsageError
from navig_home.inventory import Device, resolve
from navig_home.providers import base as provider_base

WAKE_VERSION = 1
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_GROUPS = {"daily": list(WEEKDAYS), "everyday": list(WEEKDAYS),
              "workdays": ["mon", "tue", "wed", "thu", "fri"],
              "weekend": ["sat", "sun"]}
MAX_RAMP_MINUTES = 60
MAX_STEPS = 120
DEFAULT_PHRASE = "Good morning"
BRIEF_TIMEOUT = 120
CRON_DAY = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
SCHTASKS_DAY = {day: day.upper() for day in WEEKDAYS}


class WakeError(HomeError):
    """The wake configuration or one of its steps is unusable."""


@dataclass
class WakeConfig:
    name: str = "Morning"
    times: list[str] = field(default_factory=lambda: ["07:00"])
    weekdays: list[str] = field(default_factory=lambda: list(DAY_GROUPS["workdays"]))
    ramp_minutes: int = 20
    brightness: int = 80
    color: str = ""
    color_temp: int = 0
    phrases: list[str] = field(default_factory=lambda: [DEFAULT_PHRASE])
    brief: str = ""
    devices: list[str] = field(default_factory=list)
    somneo: str = ""
    somneo_alarm: str = ""
    room: str = ""
    steps: int = 12

    @property
    def greeting(self) -> str:
        return self.phrases[0] if self.phrases else DEFAULT_PHRASE

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "times": list(self.times),
            "weekdays": list(self.weekdays),
            "ramp_minutes": self.ramp_minutes,
            "brightness": self.brightness,
            "color": self.color,
            "color_temp": self.color_temp,
            "phrases": list(self.phrases),
            "brief": self.brief,
            "devices": list(self.devices),
            "somneo": self.somneo,
            "somneo_alarm": self.somneo_alarm,
            "room": self.room,
            "steps": self.steps,
        }


@dataclass
class WakeStep:
    offset_seconds: int
    action: str
    target: str
    detail: str
    at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"offset": self.offset_seconds, "at": self.at, "action": self.action,
                "target": self.target, "detail": self.detail}


@dataclass
class WakePlan:
    config: WakeConfig
    steps: list[WakeStep]

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.config.name, "times": list(self.config.times),
                "weekdays": list(self.config.weekdays),
                "duration_seconds": self.duration_seconds,
                "steps": [step.as_dict() for step in self.steps]}

    @property
    def duration_seconds(self) -> int:
        if not self.steps:
            return 0
        return max(step.offset_seconds for step in self.steps) - min(
            step.offset_seconds for step in self.steps)


@dataclass
class StepOutcome:
    index: int
    action: str
    target: str
    ok: bool
    detail: str = ""
    error: str = ""
    hint: str = ""
    skipped: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"index": self.index, "action": self.action, "target": self.target,
                "ok": self.ok, "detail": self.detail, "error": self.error,
                "hint": self.hint, "skipped": self.skipped}


@dataclass
class WakeResult:
    name: str
    dry_run: bool
    steps: list[StepOutcome] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(step.ok for step in self.steps)

    @property
    def failures(self) -> int:
        return sum(1 for step in self.steps if not step.ok)

    @property
    def skipped(self) -> int:
        return sum(1 for step in self.steps if step.skipped)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "name": self.name, "dry_run": self.dry_run,
                "steps": [step.as_dict() for step in self.steps],
                "failures": self.failures, "skipped": self.skipped}


# ── parsing / loading ────────────────────────────────────────────────────


def parse_time(value: Any) -> tuple[int, int]:
    text = str(value or "").strip()
    for pattern in ("%H:%M", "%H:%M:%S", "%Hh%M"):
        try:
            parsed = datetime.datetime.strptime(text, pattern)
            return parsed.hour, parsed.minute
        except ValueError:
            continue
    raise WakeError(f"could not read wake time {value!r}", "use 24-hour HH:MM, e.g. 07:00")


def parse_weekdays(value: Any) -> list[str]:
    if value is None:
        return list(DAY_GROUPS["workdays"])
    if isinstance(value, str):
        text = value.strip().lower()
        if text in DAY_GROUPS:
            return list(DAY_GROUPS[text])
        parts = [part.strip() for part in text.replace(";", ",").split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        parts = [str(part).strip().lower() for part in value if str(part).strip()]
    else:
        raise WakeError("weekdays must be a list of day names (mon…sun)")
    if not parts:
        return list(DAY_GROUPS["workdays"])
    unknown = [part for part in parts if part not in WEEKDAYS]
    if unknown:
        raise WakeError(f"unknown weekday(s): {', '.join(unknown)}",
                        f"use {', '.join(WEEKDAYS)}, or workdays/weekend/daily")
    return [day for day in WEEKDAYS if day in parts]


def _int(value: Any, label: str, low: int, high: int, default: int) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise WakeError(f"{label} must be a whole number, got {value!r}") from exc
    if not low <= number <= high:
        raise WakeError(f"{label} must be between {low} and {high}, got {number}")
    return number


def _phrases(value: Any) -> list[str]:
    if value is None:
        return [DEFAULT_PHRASE]
    if isinstance(value, str):
        entries = [value.strip()] if value.strip() else []
    elif isinstance(value, (list, tuple)):
        entries = [str(entry).strip() for entry in value if str(entry).strip()]
    else:
        raise WakeError("phrase must be a string or a list of strings")
    return entries or [DEFAULT_PHRASE]


def _brief(value: Any) -> str:
    if value in (None, False, "", "false", "off", "no"):
        return ""
    if value is True:
        return "navig debrief"
    text = str(value).strip()
    return text


def load(path: Path | None = None) -> WakeConfig:
    """Read ``wake.yaml``; a missing file is a configuration error with the template."""
    target = Path(path) if path is not None else paths.wake_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise NotConfigured(
            "no wake configuration yet",
            f"create {target} — e.g.\n"
            "  version: 1\n"
            "  times: [\"07:00\"]\n"
            "  weekdays: [mon, tue, wed, thu, fri]\n"
            "  ramp_minutes: 20\n"
            "  brightness: 80\n"
            "  devices: [desk-lamp]",
        ) from exc
    except OSError as exc:
        raise WakeError(f"could not read {target}: {exc}") from exc
    if not text.strip():
        raise WakeError(f"{target} is empty", "delete it or fill in the wake settings")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise WakeError(f"{target} is not valid YAML: {str(exc)[:200]}",
                        f"fix {target} by hand") from exc
    if data is None:
        raise WakeError(f"{target} is empty", "fill in the wake settings")
    if not isinstance(data, dict):
        raise WakeError(f"{target} must be a mapping")
    if data.get("version") not in (None, WAKE_VERSION):
        raise WakeError(f"unsupported wake config version {data.get('version')!r}",
                        f"this plugin reads version {WAKE_VERSION}")

    raw_times = data.get("times", data.get("time"))
    if raw_times is None:
        times: list[str] = ["07:00"]
    elif isinstance(raw_times, str):
        times = [raw_times]
    elif isinstance(raw_times, (list, tuple)):
        times = [str(item) for item in raw_times if str(item).strip()]
    else:
        raise WakeError("times must be a list like [\"07:00\"]")
    if not times:
        raise WakeError("times must contain at least one HH:MM time")
    normalized_times = []
    for value in times:
        hour, minute = parse_time(value)
        normalized_times.append(f"{hour:02d}:{minute:02d}")

    devices = data.get("devices") or []
    if isinstance(devices, str):
        devices = [part.strip() for part in devices.split(",") if part.strip()]
    if not isinstance(devices, (list, tuple)):
        raise WakeError("devices must be a list of inventory ids")
    somneo = str(data.get("somneo") or "").strip()
    if somneo and somneo not in devices:
        devices = [*devices, somneo]
    color = str(data.get("color") or "").strip()
    if color:
        try:
            provider_base.parse_hex_color(color)
        except ValueError as exc:
            raise WakeError(f"{color!r} is not a colour", "use #rrggbb") from exc
        if not color.startswith("#"):
            color = f"#{color}"
    color_temp = _int(data.get("color_temp"), "color_temp", 1000, 12000, 0)
    if color and color_temp:
        raise WakeError("set either color or color_temp, not both")

    return WakeConfig(
        name=str(data.get("name") or "Morning").strip() or "Morning",
        times=normalized_times,
        weekdays=parse_weekdays(data.get("weekdays", data.get("days"))),
        ramp_minutes=_int(data.get("ramp_minutes", data.get("ramp")),
                          "ramp_minutes", 1, MAX_RAMP_MINUTES, 20),
        brightness=_int(data.get("brightness"), "brightness", 0, 100, 80),
        color=color,
        color_temp=color_temp,
        phrases=_phrases(data.get("phrase", data.get("phrases"))),
        brief=_brief(data.get("brief")),
        devices=[str(item) for item in devices],
        somneo=somneo,
        somneo_alarm=str(data.get("somneo_alarm") or "").strip(),
        room=str(data.get("room") or "").strip(),
        steps=_int(data.get("steps"), "steps", 2, MAX_STEPS, 12),
    )


# ── the timeline ─────────────────────────────────────────────────────────


def _ramp_offsets(config: WakeConfig) -> list[int]:
    total = config.ramp_minutes * 60
    steps = config.steps
    return [round(-total + (total * index) / (steps - 1)) for index in range(steps)]


def format_offset(seconds: int) -> str:
    sign = "-" if seconds < 0 else "+"
    value = abs(int(seconds))
    return f"T{sign}{value // 60:02d}:{value % 60:02d}"


def plan(config: WakeConfig, *, now: datetime.datetime | None = None) -> WakePlan:
    """The full timeline, absolute clock times included."""
    base = now or datetime.datetime.now()
    wake_time = datetime.datetime.combine(base.date(), datetime.time(
        *parse_time(config.times[0]))).replace(microsecond=0)
    steps: list[WakeStep] = []
    lamp_target = ", ".join(device for device in config.devices
                            if device and device != config.somneo)
    if config.somneo:
        steps.append(WakeStep(
            -config.ramp_minutes * 60, "somneo-sunrise", config.somneo,
            f"software sunrise over {config.ramp_minutes} min"
            + (f" · {config.somneo_alarm}" if config.somneo_alarm else "")))
    if lamp_target:
        for index, offset in enumerate(_ramp_offsets(config)):
            fraction = index / (config.steps - 1)
            level = round(config.brightness * fraction)
            command = f"brightness {level}%"
            if index == 0:
                if config.color:
                    command += f" · colour {config.color}"
                elif config.color_temp:
                    command += f" · {config.color_temp}K"
            steps.append(WakeStep(offset, "ramp", lamp_target, command))
    steps.append(WakeStep(0, "speak", config.room or "all rooms",
                          f'"{config.greeting}"'))
    if config.brief:
        steps.append(WakeStep(5, "brief", "navig debrief", config.brief))
    for step in steps:
        step.at = (wake_time + datetime.timedelta(seconds=step.offset_seconds)).strftime(
            "%H:%M:%S")
    steps.sort(key=lambda item: item.offset_seconds)
    return WakePlan(config=config, steps=steps)


# ── execution ────────────────────────────────────────────────────────────


def _resolve_devices(config: WakeConfig, devices: list[Device]) -> tuple[list[Device], Device | None]:
    lamps: list[Device] = []
    somneo: Device | None = None
    for device_id in config.devices:
        device = resolve(device_id, devices)
        if config.somneo and device.id == config.somneo:
            somneo = device
        else:
            lamps.append(device)
    if somneo is None and config.somneo:
        somneo = resolve(config.somneo, devices)
    return lamps, somneo


def _run_ramp(
    config: WakeConfig,
    lamps: list[Device],
    *,
    dry_run: bool,
    sleep: Callable[[float], None],
    result: WakeResult,
) -> None:
    if not lamps:
        return
    offsets = _ramp_offsets(config)
    interval = config.ramp_minutes * 60 / max(1, len(offsets) - 1)
    active = list(lamps)
    for index, _offset in enumerate(offsets):
        fraction = index / (len(offsets) - 1)
        level = round(config.brightness * fraction)
        command: dict[str, Any] = {"brightness": level}
        if index == 0 and config.color:
            command["color"] = config.color
        if index == 0 and config.color_temp:
            command["color_temp"] = config.color_temp
        target = ", ".join(device.id for device in active)
        if dry_run:
            result.steps.append(StepOutcome(
                len(result.steps), "ramp", target, True,
                detail=f"would set brightness {level}%" +
                       (f", colour {config.color}" if index == 0 and config.color else "")))
        else:
            failures: list[tuple[Device, HomeError]] = []
            for device in list(active):
                try:
                    control.settings(device, command)
                except HomeError as exc:
                    failures.append((device, exc))
                    active.remove(device)
            if failures:
                device, exc = failures[0]
                result.steps.append(StepOutcome(
                    len(result.steps), "ramp", target, False,
                    error=f"{device.id}: {exc}", hint=exc.hint))
            else:
                result.steps.append(StepOutcome(
                    len(result.steps), "ramp", target, True,
                    detail=f"brightness {level}%"))
        if not active and not dry_run:
            break
        if not dry_run and index < len(offsets) - 1:
            sleep(interval)


def _speak_step(
    config: WakeConfig,
    devices: list[Device],
    *,
    dry_run: bool,
    speaker: Callable[..., dict[str, Any]],
    result: WakeResult,
) -> None:
    if dry_run:
        result.steps.append(StepOutcome(
            len(result.steps), "speak", config.room or "all rooms", True,
            detail=f'would say "{config.greeting}"'))
        return
    try:
        payload = speaker(config.greeting, devices=devices, room=config.room)
    except HomeError as exc:
        result.steps.append(StepOutcome(
            len(result.steps), "speak", config.room or "all rooms", False,
            error=str(exc), hint=exc.hint))
        return
    delivered = payload.get("delivered") or []
    result.steps.append(StepOutcome(
        len(result.steps), "speak", config.room or "all rooms", True,
        detail=f'said "{config.greeting}" via {len(delivered)} channel(s)'))


def default_brief_runner(command: str) -> str:
    """Run the brief command and return its text; honest error when it cannot run."""
    parts = shlex.split(command)
    if not parts:
        raise WakeError("the brief command is empty")
    executable = parts[0]
    if shutil.which(executable) is None and not Path(executable).exists():
        raise WakeError(
            f"the brief command {executable!r} is not installed or not on PATH",
            "set `brief: false`, or point it at a command that exists "
            "(e.g. 'navig debrief')")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(  # noqa: S603 - operator-authored config command
            parts, capture_output=True, text=True, timeout=BRIEF_TIMEOUT,
            encoding="utf-8", creationflags=flags, errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WakeError(f"the brief command failed to run: {str(exc)[:160]}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[:160]
        raise WakeError(f"the brief command exited {completed.returncode}: {detail}")
    return completed.stdout.strip()


def run(
    config: WakeConfig,
    devices: list[Device],
    *,
    dry_run: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    speaker: Callable[..., dict[str, Any]] | None = None,
    brief_runner: Callable[[str], str] = default_brief_runner,
) -> WakeResult:
    """Run the whole wake-up now: Somneo sunrise → lamp ramp → greeting → brief."""
    speaker = speaker or speech.speak
    lamps, somneo = _resolve_devices(config, devices)
    if not lamps and somneo is None:
        raise UsageError(
            "the wake configuration names no devices",
            "add `devices: [<inventory id>]` to wake.yaml — `navig home list` shows ids")
    result = WakeResult(name=config.name, dry_run=dry_run)

    if somneo is not None:
        provider = providers.provider_for(somneo)
        readiness = provider.ready()
        if not readiness.ready:
            result.steps.append(StepOutcome(
                len(result.steps), "somneo-sunrise", somneo.id, True,
                detail=f"skipped — {readiness.detail}", skipped=True))
        elif dry_run:
            result.steps.append(StepOutcome(
                len(result.steps), "somneo-sunrise", somneo.id, True,
                detail=f"would run a {config.ramp_minutes}-minute sunrise"))
        elif hasattr(provider, "sunrise"):
            try:
                provider.sunrise(somneo, minutes=config.ramp_minutes, steps=config.steps,
                                 sleep=sleep)
                result.steps.append(StepOutcome(
                    len(result.steps), "somneo-sunrise", somneo.id, True,
                    detail=f"sunrise over {config.ramp_minutes} min"))
            except HomeError as exc:
                result.steps.append(StepOutcome(
                    len(result.steps), "somneo-sunrise", somneo.id, False,
                    error=str(exc), hint=exc.hint))
        else:  # pragma: no cover - every real somneo has sunrise
            result.steps.append(StepOutcome(
                len(result.steps), "somneo-sunrise", somneo.id, True,
                detail="skipped — this provider has no sunrise ramp", skipped=True))

    _run_ramp(config, lamps, dry_run=dry_run, sleep=sleep, result=result)
    _speak_step(config, devices, dry_run=dry_run, speaker=speaker, result=result)

    if config.brief:
        if dry_run:
            result.steps.append(StepOutcome(
                len(result.steps), "brief", "navig debrief", True,
                detail=f"would run: {config.brief}"))
        else:
            try:
                text = brief_runner(config.brief)
                first_line = next((line for line in text.splitlines() if line.strip()), "")
                result.steps.append(StepOutcome(
                    len(result.steps), "brief", "navig debrief", True,
                    detail=first_line[:120] or "ran"))
            except HomeError as exc:
                result.steps.append(StepOutcome(
                    len(result.steps), "brief", "navig debrief", True,
                    detail=f"skipped — {exc}", skipped=True))
    return result


def test(
    config: WakeConfig,
    devices: list[Device],
    *,
    speaker: Callable[..., dict[str, Any]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> WakeResult:
    """A 2-second demo: lamps to 10%, then 100%, then the greeting."""
    speaker = speaker or speech.speak
    lamps, somneo = _resolve_devices(config, devices)
    if not lamps and somneo is None:
        raise UsageError("the wake configuration names no devices",
                         "add `devices: [...]` to wake.yaml")
    result = WakeResult(name=config.name, dry_run=False)
    if somneo is not None:
        provider = providers.provider_for(somneo)
        if provider.ready().ready:
            try:
                provider.power(somneo, True)
                result.steps.append(StepOutcome(
                    len(result.steps), "somneo", somneo.id, True, detail="light on"))
            except HomeError as exc:
                result.steps.append(StepOutcome(
                    len(result.steps), "somneo", somneo.id, False, error=str(exc),
                    hint=exc.hint))
    for percent in (10, 100):
        active = list(lamps)
        if not active:
            break
        target = ", ".join(device.id for device in active)
        failures = []
        for device in list(active):
            try:
                control.settings(device, {"brightness": percent})
            except HomeError as exc:
                failures.append(exc)
                active.remove(device)
        if failures:
            result.steps.append(StepOutcome(
                len(result.steps), "ramp", target, False, error=str(failures[0]),
                hint=getattr(failures[0], "hint", "")))
        else:
            result.steps.append(StepOutcome(
                len(result.steps), "ramp", target, True, detail=f"brightness {percent}%"))
        if percent == 10:
            sleep(0.5)
    _speak_step(config, devices, dry_run=False, speaker=speaker, result=result)
    return result


# ── scheduling ───────────────────────────────────────────────────────────


def schedule_commands(config: WakeConfig) -> dict[str, Any]:
    """The exact commands that make the wake-up happen every configured morning."""
    hour, minute = parse_time(config.times[0])
    cron_days = ",".join(str(CRON_DAY[day]) for day in config.weekdays)
    if len(config.weekdays) == 7:
        cron_days = "*"
    cron = f"{minute} {hour} * * {cron_days}"
    schtasks_days = ",".join(SCHTASKS_DAY[day] for day in config.weekdays)
    time_text = f"{hour:02d}:{minute:02d}"
    if len(config.weekdays) == 7:
        schtasks = (f'schtasks /Create /TN "NAVIG wake" /SC DAILY /ST {time_text} '
                    '/TR "navig-home wake run" /F')
    else:
        schtasks = (f'schtasks /Create /TN "NAVIG wake" /SC WEEKLY /D {schtasks_days} '
                    f'/ST {time_text} /TR "navig-home wake run" /F')
    navig_cron = f'navig cron add "Morning wake" "{cron}" "navig home wake run" --exec'
    return {
        "times": list(config.times),
        "weekdays": list(config.weekdays),
        "cron": cron,
        "cron_line": f"{cron} navig home wake run",
        "schtasks": schtasks,
        "navig_cron": navig_cron,
        "note": ("schtasks runs as the current user when logged in; add /RU for a "
                 "different account. `navig cron` needs the gateway running."),
    }
