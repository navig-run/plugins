"""`navig home projector` — PJLink control, one command, every action.

`navig home projector <id> status|on|off|input|mute|unmute|lamp|errors|name [value]`

The projector must be a ``pjlink`` device in the inventory (port 4352). Its optional
PJLink password is read from the environment variable named in the device's ``token_env``.
"""

from __future__ import annotations

import typer
from navig_sdk import console as ch

from navig_home.commands._common import esc, fail, json_out as _emit_json, resolve_device
from navig_home.errors import HomeError, UsageError
from navig_home.providers import pjlink

ACTIONS = ("status", "on", "off", "input", "mute", "unmute", "lamp", "errors", "name")

def projector_cmd(
    device: str = typer.Argument(..., help="Projector inventory id."),
    action: str = typer.Argument("status", help=f"One of: {', '.join(ACTIONS)}."),
    value: str = typer.Argument("", help="Input (hdmi1, digital 1) for `input`."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Drive one PJLink projector."""
    wanted = str(action or "status").strip().lower()
    if wanted not in ACTIONS:
        fail(UsageError(f"unknown projector action {action!r}",
                        f"one of: {', '.join(ACTIONS)}"))
    chosen = resolve_device(device)
    if chosen.provider != "pjlink":
        fail(UsageError(
            f"{chosen.id!r} uses provider {chosen.provider!r}, not PJLink",
            "add the projector with `navig home add ... --kind media --provider pjlink "
            "--address <ip>`"))
    try:
        payload = pjlink.projector_action(chosen, wanted, value)
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json({"ok": True, "device": chosen.id, "action": wanted, "result": payload})
        return
    if wanted == "status":
        state = payload.get("state") or {}
        ch.success(f"{chosen.name} — {state.get('power', 'unknown')}")
        for key, value_text in (state.get("attributes") or {}).items():
            ch.console.print(f"  [dim]{esc(key)}[/dim]  {esc(value_text)}")
    elif wanted == "input" and "input" in payload:
        ch.success(f"{chosen.name} input set")
    elif wanted == "lamp":
        lamps = payload.get("lamps") or []
        ch.success(f"{chosen.name} — {len(lamps)} lamp(s) reported")
        for index, lamp in enumerate(lamps, start=1):
            ch.console.print(f"  lamp {index}: {esc(lamp.get('hours'))} h"
                             + (" [green]on[/green]" if lamp.get("on") else ""))
    elif wanted == "errors":
        errors = payload.get("errors") or {}
        worst = "ok" if all(value == "ok" for value in errors.values()) else "attention"
        (ch.success if worst == "ok" else ch.warning)(
            f"{chosen.name} — {worst}")
        for key, value_text in errors.items():
            ch.console.print(f"  [dim]{esc(key)}[/dim]  {esc(value_text)}")
    else:
        ch.success(f"{chosen.name}: {wanted}")
    if wanted not in ("status", "lamp", "errors"):
        ch.dim("next: navig home projector <id> status")
