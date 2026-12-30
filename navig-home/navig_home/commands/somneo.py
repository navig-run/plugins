"""`navig home somneo` — the Philips wake-up light's own verbs.

`navig home somneo <id> status|on|off|brightness <n>|sunrise <min>|sunset|alarm`
`navig home somneo <id> alarm --time 07:00 [--days workdays] [--minutes 30] [--level 20]`

The device is a ``somneo`` inventory entry with its LAN IP. The wake-up itself is usually
driven by `navig home wake run`; this command is for direct control and for programming
the light's own alarm/sunrise curve when one is wanted.
"""

from __future__ import annotations

import typer
from navig_sdk import console as ch

from navig_home.commands._common import esc, fail, json_out as _emit_json, resolve_device
from navig_home.errors import HomeError, UsageError
from navig_home.providers import somneo

ACTIONS = ("status", "probe", "on", "off", "brightness", "sunrise", "sunset", "alarm",
           "alarms", "dismiss", "snooze", "night-light", "display")

def somneo_cmd(
    device: str = typer.Argument(..., help="Somneo inventory id."),
    action: str = typer.Argument("status", help=f"One of: {', '.join(ACTIONS)}."),
    value: str = typer.Argument("", help="brightness 0–100, sunrise minutes, on/off for night-light."),
    at: str = typer.Option("", "--time", help="Alarm time HH:MM (with `alarm`)."),
    days: str = typer.Option("daily", "--days",
                             help="daily|workdays|weekend or mon,tue,… (with `alarm`)."),
    minutes: int = typer.Option(30, "--minutes", help="Sunrise/sunset duration in minutes."),
    level: int = typer.Option(20, "--level", help="Sunrise/sunset level 0–25."),
    curve: str = typer.Option("sunny day", "--curve",
                              help="sunny day|island red|nordic white."),
    sound: str = typer.Option("off", "--sound", help="off|wake-up|radio (with `alarm`)."),
    channel: str = typer.Option("", "--channel", help="Wake sound or FM preset 1–5."),
    steps: int = typer.Option(12, "--steps", help="Software sunrise ramp steps (2–120)."),
    display_brightness: int = typer.Option(0, "--display-brightness",
                                           help="0 = leave, 1–6 = set (with `display`)."),
    display_on: bool = typer.Option(False, "--display-always-on",
                                    help="Always-on display (with `display`)."),
    slot: str = typer.Option("", "--alarm-slot", help="alarm0…alarm15 (default: the device's)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Control the Somneo light directly."""
    wanted = str(action or "status").strip().lower()
    if wanted not in ACTIONS:
        fail(UsageError(f"unknown Somneo action {action!r}",
                        f"one of: {', '.join(ACTIONS)}"))
    chosen = resolve_device(device)
    if chosen.provider != "somneo":
        fail(UsageError(
            f"{chosen.id!r} uses provider {chosen.provider!r}, not somneo",
            "add the wake light with `navig home add ... --kind light --provider somneo "
            "--address <ip>`"))
    try:
        if wanted == "status":
            payload = {"provider": "somneo", "state": somneo.state(chosen)}
        elif wanted == "probe":
            payload = {"provider": "somneo", "probe": somneo.probe(chosen)}
        elif wanted == "on":
            payload = somneo.power(chosen, True)
        elif wanted == "off":
            payload = somneo.power(chosen, False)
        elif wanted == "brightness":
            if not value.strip():
                fail(UsageError("brightness needs a value",
                                "e.g. navig home somneo wake-light brightness 40"))
            payload = somneo.apply(chosen, {"brightness": int(value)})
        elif wanted == "sunrise":
            duration = int(value) if value.strip().isdigit() else minutes
            payload = somneo.sunrise(chosen, minutes=duration, steps=steps)
        elif wanted == "sunset":
            payload = somneo.sunset(chosen, minutes=minutes, level=level, curve=curve)
        elif wanted == "alarm":
            if not at.strip():
                fail(UsageError("`alarm` needs --time HH:MM",
                                "e.g. navig home somneo wake-light alarm --time 07:00"))
            payload = somneo.alarm(
                chosen, at=at, days=days, alarm=slot or chosen.alarm,
                level=level, minutes=minutes, curve=curve, sound=sound,
                channel=channel)
        elif wanted == "alarms":
            payload = somneo.alarm_list(chosen)
        elif wanted == "dismiss":
            payload = somneo.dismiss_alarm(chosen)
        elif wanted == "snooze":
            payload = somneo.snooze_alarm(chosen)
        elif wanted == "display":
            if not display_on and display_brightness == 0:
                fail(UsageError("display needs --display-always-on or --display-brightness",
                                "e.g. navig home somneo wake-light display --display-brightness 3"))
            payload = somneo.set_display(
                chosen, always_on=display_on if display_on else None,
                brightness=display_brightness or None)
        else:  # night-light
            on = str(value or "on").strip().lower() not in ("off", "false", "0", "no")
            payload = somneo.night_light(chosen, on)
    except HomeError as exc:
        fail(exc)
    except (TypeError, ValueError) as exc:
        fail(UsageError(f"could not read {value!r}: {exc}",
                        "pass a plain number, e.g. 40"))
    if json_out:
        _emit_json({"ok": True, "device": chosen.id, "action": wanted, "result": payload})
        return
    if wanted == "status":
        state = payload.get("state") or {}
        ch.success(f"{chosen.name} — light {state.get('power', 'unknown')}")
        for key, value_text in (state.get("attributes") or {}).items():
            ch.console.print(f"  [dim]{esc(key)}[/dim]  {esc(value_text)}")
        ch.dim("next: navig home wake plan  (the full morning timeline)")
        return
    if wanted == "probe":
        probe_result = payload.get("probe") or {}
        if probe_result.get("supported"):
            verified = probe_result.get("verified")
            ch.success(f"{chosen.name} answers the local JSON API at "
                       f"{probe_result.get('host')}")
            ch.console.print(f"  model  {esc(probe_result.get('model') or 'unknown')}")
            if verified:
                ch.dim("verified HF3670/HF3672-class model — light/alarm control enabled")
            else:
                ch.warning(esc(probe_result.get("hint") or
                               "model not verified; control may differ"))
        else:
            ch.warning(f"{chosen.name} does not expose the local JSON API")
            ch.dim(esc(probe_result.get("reason") or ""))
            ch.dim(esc(probe_result.get("fallback") or somneo.FALLBACK_HINT))
        return
    if wanted == "alarm":
        ch.success(f"{chosen.name} alarm {payload.get('slot')} set for "
                   f"{payload.get('time')} ({', '.join(payload.get('days') or [])})")
        ch.dim(f"sunrise {payload.get('curve')} · level {payload.get('level')} · "
               f"{payload.get('minutes')} min · sound {payload.get('sound') or 'off'}")
        return
    if wanted == "alarms":
        ch.success(f"{chosen.name} — {len(payload.get('alarms') or [])} alarm slot(s)")
        for alarm in payload.get("alarms") or []:
            flag = "[green]●[/green]" if alarm.get("enabled") else "[dim]○[/dim]"
            ch.console.print(f"  {flag} {esc(alarm.get('slot'))}  {esc(alarm.get('time'))}"
                             f"  {esc(', '.join(alarm.get('days') or []))}")
        return
    if wanted == "display":
        ch.success(f"{chosen.name}: display set")
        return
    ch.success(f"{chosen.name}: {wanted}")
    ch.dim(f"next: navig home somneo {esc(chosen.id)} status")
