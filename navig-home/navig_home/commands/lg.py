"""`navig home lg` — LG ThinQ washer, dryer and dishwasher.

Status is read (legacy ``wideq`` OAuth session, or a ThinQ Connect PAT); cycle control
(start/pause/stop) is ThinQ Connect only, because that is the only backend whose control
payloads are documented and model-validated. A missing backend always says exactly which
command or environment variable unblocks it — never a silent no-op.
"""

from __future__ import annotations

import time
from typing import Any

import typer
from navig_sdk import console as ch

from navig_home import watch
from navig_home.commands._common import esc, fail, json_out as _emit_json, resolve_device
from navig_home.errors import HomeError, UsageError
from navig_home.providers import lg as lg_provider

lg_app = typer.Typer(
    name="lg",
    help="LG ThinQ appliances: sign in, list, status, cycle control, and a watch loop.",
    no_args_is_help=True,
    add_completion=False,
)

_sleep = time.sleep


def _lg_device(target: str):
    device = resolve_device(target)
    if device.provider != "lg":
        fail(UsageError(
            f"{device.id} is not an LG device (provider {device.provider or 'none'})",
            "add it with `navig home add ... --provider lg --kind washer --dev-id <id>`"))
    return device


def _state_line(state: dict[str, Any]) -> str:
    attributes = state.get("attributes") or {}
    parts = [
        esc(attributes.get("label") or state.get("state") or "unknown"),
        esc(str(attributes.get("remaining") or "—")),
    ]
    if attributes.get("course"):
        parts.append(esc(str(attributes["course"])))
    if attributes.get("error"):
        parts.append(f"[red]{esc(str(attributes['error']))}[/red]")
    return " · ".join(parts)


@lg_app.command("login")
def login_cmd(
    country: str = typer.Option("FR", "--country", "-c",
                                help="LG account country/region (two letters)."),
    language: str = typer.Option("", "--language", help="Override the language code."),
    browser: bool = typer.Option(True, "--browser/--no-browser",
                                 help="Open LG's sign-in page automatically."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Sign in to the LG account (OAuth); stores the refresh token owner-only."""
    def on_url(url: str) -> None:
        ch.dim("LG sign-in URL (no secret):")
        ch.console.print(f"[link={url}]{esc(url)}[/link]")

    def prompt() -> str:
        return typer.prompt("Paste the final lg.com redirect URL", hide_input=True)

    try:
        payload = lg_provider.login(
            country,
            language,
            prompt=prompt,
            opener=(None if browser else (lambda _url: None)),
            on_url=on_url,
        )
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json(payload)
        return
    ch.success(f"signed in to LG ({payload.get('country')}) — "
               f"{payload.get('devices')} device(s) listed")
    ch.dim(f"session stored owner-only at {payload.get('session')} (refresh token only)")
    ch.dim("next: navig home lg devices  (then add the appliances with --provider lg)")


@lg_app.command("logout")
def logout_cmd(json_out: bool = typer.Option(False, "--json")) -> None:
    """Forget the LG sign-in (deletes the stored refresh token)."""
    try:
        payload = lg_provider.logout()
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json(payload)
        return
    if payload.get("removed"):
        ch.success("LG sign-in removed")
    else:
        ch.info("there was no stored LG sign-in")
    ch.dim("a ThinQ Connect PAT in NAVIG_LG_PAT, if set, still works for control/status")


@lg_app.command("devices")
def devices_cmd(
    source: str = typer.Option("auto", "--source", "-s",
                               help="auto|wideq|thinq (which LG cloud to ask)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """List the LG appliances visible to the signed-in account."""
    try:
        rows = lg_provider.devices(source)
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json({"ok": True, "count": len(rows), "devices": rows})
        return
    if not rows:
        ch.warning("the LG account lists no washer/dryer/dishwasher")
        ch.dim("open the LG ThinQ app once, then retry `navig home lg devices`")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Kind", no_wrap=True)
    table.add_column("Name")
    table.add_column("Device id", no_wrap=True)
    table.add_column("Model", no_wrap=True)
    table.add_column("Backend", no_wrap=True)
    for row in rows:
        table.add_row(esc(row.get("kind", "")), esc(row.get("name", "")),
                      esc(row.get("id", "")), esc(row.get("model", "")) or "[dim]—[/dim]",
                      esc(row.get("backend", "")))
    ch.console.print(table)
    ch.dim("next: navig home add \"Washer\" --provider lg --kind washer --dev-id <id>")
    ch.dim("control (start/pause/stop) needs a ThinQ Connect PAT: set NAVIG_LG_PAT")


@lg_app.command("status")
def status_cmd(
    device: str = typer.Argument(..., help="LG device id in the inventory."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Read one appliance's state, remaining time and course."""
    chosen = _lg_device(device)
    try:
        state = lg_provider.state(chosen)
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json({"ok": True, "device": chosen.id, "state": state})
        return
    attributes = state.get("attributes") or {}
    ch.success(f"{esc(chosen.name)} — {_state_line(state)}")
    details = [
        ("backend", attributes.get("backend")),
        ("course", attributes.get("course")),
        ("mode", attributes.get("mode")),
        ("initial", attributes.get("initial_minutes")),
        ("error", attributes.get("error")),
        ("model", attributes.get("model")),
    ]
    for label, value in details:
        if value not in (None, ""):
            ch.dim(f"  {label}: {esc(value)}")
    ch.dim("start/pause/stop: navig home lg start|pause|stop <device>")


@lg_app.command("watch")
def watch_cmd(
    device: str = typer.Argument(..., help="LG device id in the inventory."),
    interval: float = typer.Option(
        lg_provider.MIN_POLL_SECONDS, "--interval",
        help="Seconds between polls. LG's floor is 300 s; lower values are raised."),
    count: int = typer.Option(0, "--count", help="Stop after N polls (0 = until Ctrl+C)."),
    announce: bool = typer.Option(False, "--announce/--no-announce",
                                  help="Speak meaningful transitions (finished, paused…)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Poll one appliance's state and remaining time; optionally announce transitions.

    LG throttles device-status calls: below one poll every 300 s it can return a 24-hour
    ban, so a shorter ``--interval`` is raised to the floor rather than obeyed.
    """
    requested = max(0.0, float(interval))
    effective = max(lg_provider.MIN_POLL_SECONDS, requested)
    throttled = requested < lg_provider.MIN_POLL_SECONDS
    chosen = _lg_device(device)
    if throttled and not json_out:
        ch.warning(f"LG allows at most one status poll every "
                   f"{lg_provider.MIN_POLL_SECONDS:.0f} s (a lower rate risks a 24 h "
                   f"ban) — polling every {effective:.0f} s instead")
    previous: dict[str, dict[str, Any]] = {}
    ticks = 0
    announced: list[dict[str, Any]] = []
    collected: list[dict[str, Any]] = []
    try:
        while True:
            state = lg_provider.state(chosen)
            row = {"device": chosen.id, "name": chosen.name, "room": chosen.room,
                   "kind": chosen.kind, "ok": True,
                   "power": state.get("power"), "state": state}
            if json_out:
                collected.append(state)
            else:
                mark = "[cyan]●[/cyan]" if state.get("power") == "on" else "[dim]○[/dim]"
                ch.console.print(f"{mark} {esc(chosen.name)} · {_state_line(state)}")
            if previous:
                events = watch.transitions(previous, {chosen.id: row})
                for event in watch.meaningful(events):
                    if json_out:
                        announced.append(event.as_dict())
                    else:
                        ch.dim(f"  {esc(event.label())}")
                if announce and events:
                    results = watch.announce(events, devices=[chosen])
                    for result in results:
                        announced.append({"line": result.line,
                                          "delivered": list(result.delivered or [])})
            previous = {chosen.id: row}
            ticks += 1
            if count and ticks >= count:
                break
            _sleep(effective)
    except KeyboardInterrupt:  # pragma: no cover - operator interruption
        if not json_out:
            ch.dim("stopped")
    if json_out:
        _emit_json({"ok": True, "device": chosen.id, "interval_seconds": effective,
                    "throttled": throttled, "ticks": collected,
                    "announcements": announced})
        return
    if announce and announced:
        ch.dim(f"{len(announced)} announcement(s) delivered")


@lg_app.command("start")
def start_cmd(
    device: str = typer.Argument(..., help="LG device id in the inventory."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Start a pre-selected cycle (ThinQ Connect PAT; Remote Start must be enabled)."""
    _cycle(device, "start", json_out)


@lg_app.command("pause")
def pause_cmd(
    device: str = typer.Argument(..., help="LG device id in the inventory."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Pause the running cycle (ThinQ Connect PAT; only where the model allows it)."""
    _cycle(device, "pause", json_out)


@lg_app.command("stop")
def stop_cmd(
    device: str = typer.Argument(..., help="LG device id in the inventory."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Stop the running cycle (ThinQ Connect PAT)."""
    _cycle(device, "stop", json_out)


def _cycle(device: str, action: str, json_out: bool) -> None:
    chosen = _lg_device(device)
    try:
        payload = lg_provider.control(chosen, action)
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json(payload)
        return
    ch.success(f"sent {action.upper()} to {esc(chosen.name)}")
    ch.dim(f"  payload: {esc(payload.get('payload'))}")
    ch.dim("status: navig home lg status " + esc(chosen.id))
