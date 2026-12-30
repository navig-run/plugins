"""navig alice — the Yandex Dialog webhook plus Yandex Station and smart-home control.

Yandex exposes no personal Alice API and no Echo-style skill marketplace model: what it
*does* offer is a public Dialogs protocol (the skill webhook) and a public smart-home API
for user applications. This plugin serves the first and drives the second, and it tells
you exactly what is missing instead of pretending.

Commands: ``serve`` · ``test`` · ``model`` · ``setup`` · ``status`` · ``station …``.
"""

from __future__ import annotations

import json
import logging
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import typer
from navig_sdk import console as ch

from navig_alice import __version__, protocol, server as server_mod
from navig_alice.backend import Backend
from navig_alice.config import DEFAULT_PORT, Settings
from navig_alice.handler import AliceHandler
from navig_alice.setup_steps import (
    cloudflared_path,
    model_document,
    setup_steps,
    validate_model,
)
from navig_alice.station import (
    StationClient,
    StationError,
    client_from_settings,
    is_speaker,
)
from navig_alice.testkit import build_button_request, build_request

CMD = "navig alice"


def _typed_path(given: str | Path) -> Path:
    """A path the operator TYPED, anchored where they typed it.

    ``navig`` chdirs into the active space before a command runs, so a relative
    ``--out`` would silently land there. Use core's resolver when available (the
    plugin also runs standalone), never a bare ``Path`` against the process cwd.
    """
    try:
        from navig.platform.paths import resolve_user_path
    except ImportError:  # pragma: no cover - standalone without navig core
        path = Path(given).expanduser()
        return path if path.is_absolute() else Path.cwd() / path
    return resolve_user_path(given)

app = typer.Typer(
    name="alice",
    help=(
        "Run a Yandex Dialog (навык Алисы) webhook for NAVIG, generate the console "
        "settings, and control Yandex Station / smart-home devices via api.iot.yandex.net."
    ),
    no_args_is_help=True,
    add_completion=False,
)

station_app = typer.Typer(
    name="station",
    help="Yandex Station and smart-home control via api.iot.yandex.net.",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(station_app, name="station")


# ── seams (monkeypatched by the tests, so no test spawns navig or binds a port) ──


def _settings() -> Settings:
    return Settings.load()


def _backend(settings: Settings) -> Backend:
    return Backend(settings=settings)


def _handler(settings: Settings, backend: Backend | None = None) -> AliceHandler:
    return AliceHandler(backend=backend, settings=settings)


def _station_client(settings: Settings) -> StationClient:
    return client_from_settings(settings)


def _serve(skill_app: server_mod.AliceApp, host: str, port: int, log_level: int) -> int:
    return server_mod.serve(host, port, skill_app, log_level=log_level)


def _warm(handler: AliceHandler) -> None:
    """Probe the dispatch verbs once at startup so the first utterance is fast."""
    try:
        for verb in ("home", "lights", "tv", "brief"):
            handler.backend.available(verb)
    except Exception:  # noqa: BLE001 - a warm-up must never prevent the server from starting
        logging.getLogger(__name__).debug("backend warm-up skipped", exc_info=True)


# ── shared output helpers ──────────────────────────────────────────────────────


def _json_out(data: Any) -> None:
    ch.emit_json(data, ensure_ascii=False)


def _fail(message: str, hint: str = "") -> None:
    ch.error(message)
    if hint:
        ch.dim(hint)
    raise typer.Exit(1)


def _write_text(path: Path, text: str) -> None:
    try:
        from navig_sdk.host import atomic_write_text  # noqa: PLC0415 - optional dependency
    except ImportError:  # pragma: no cover - navig-sdk is a declared dependency
        path.write_text(text, encoding="utf-8")
        return
    atomic_write_text(path, text)


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=level,
            format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        )
    logging.getLogger("navig_alice").setLevel(level)


def _probe(host: str, port: int, timeout: float = 0.6) -> dict[str, Any]:
    """What (if anything) answers on that port: our webhook, someone else, or nothing."""
    url = f"http://{host}:{port}{server_mod.HEALTH_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - loopback
            data = json.loads(response.read(65536).decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return {"kind": "down"}
    if isinstance(data, dict) and data.get("service") == "navig-alice":
        return {"kind": "ours", "health": data}
    service = data.get("service") if isinstance(data, dict) else None
    return {"kind": "foreign", "service": str(service or "another service")}


def _print_banner(settings: Settings, host: str, port: int) -> None:
    from rich.panel import Panel

    tunnel = cloudflared_path() or "cloudflared"
    lines = [
        f"[bold]Webhook[/bold]     http://{host}:{port}{server_mod.ALICE_PATH}",
        f"[bold]Health[/bold]      http://{host}:{port}{server_mod.HEALTH_PATH}",
        "[bold]Skill id[/bold]    "
        + (settings.masked_skill_id() if settings.skill_id else "not pinned yet"),
        "[bold]Token[/bold]       "
        + (settings.masked_token() if settings.iot_configured else "not configured (station only)"),
        f"[bold]Tunnel[/bold]      {tunnel} tunnel --url http://127.0.0.1:{port}",
        "[bold]Next[/bold]        console webhook = https://<tunnel-host>/alice",
    ]
    ch.console.print(Panel("\n".join(lines), title="navig-alice — Yandex Dialog webhook",
                           border_style="cyan"))


def _short_type(value: object) -> str:
    text = str(value or "").strip()
    for prefix in ("devices.types.", "devices.capabilities."):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text.replace("_", " ")


def _state_value(state: dict[str, Any]) -> str:
    if not isinstance(state, dict) or not state:
        return "—"
    instance = state.get("instance")
    value = state.get("value")
    if isinstance(value, dict):
        rendered = json.dumps(value, ensure_ascii=False)
    elif isinstance(value, bool):
        rendered = "on" if value else "off"
    else:
        rendered = str(value if value is not None else "—")
    return f"{instance}={rendered}" if instance else rendered


def _result_envelope(result: Any) -> dict[str, Any]:
    return {
        "ok": bool(getattr(result, "ok", False)),
        "status": getattr(result, "status", ""),
        "request_id": getattr(result, "request_id", ""),
        "error_code": getattr(result, "error_code", ""),
        "error_message": getattr(result, "error_message", ""),
    }


# ── commands ───────────────────────────────────────────────────────────────────


@app.command("model")
def model(
    out: Path | None = typer.Option(
        None, "--out", "-o", help="Write the console settings JSON to this file."
    ),
    name: str = typer.Option("", "--name", help="Skill name (default: NAVIG)."),
    activation: str = typer.Option(
        "", "--activation", help="Activation name (default: navig)."
    ),
    json_out: bool = typer.Option(
        False, "--json", help="With --out, print a machine-readable summary."
    ),
) -> None:
    """Print the exact Yandex Dialogs console fields, phrases and intents."""
    settings = _settings()
    try:
        devices = _backend(settings).inventory()
    except Exception:  # noqa: BLE001 - a broken inventory must not break the model
        devices = []
    document = model_document(
        settings,
        devices=devices,
        name=(name or "NAVIG").strip(),
        activation=(activation or "navig").strip(),
    )
    problems = validate_model(document)
    if problems:
        _fail("the generated skill specification is invalid", "; ".join(problems))
    rendered = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    if out is None:
        sys.stdout.write(rendered)
        return
    target = _typed_path(out)
    try:
        _write_text(target, rendered)
    except OSError as exc:
        _fail(f"couldn't write {target}", str(exc))
    summary = {
        "ok": True,
        "path": str(target),
        "skill": document["skill"]["name"],
        "activation_name": document["skill"]["activation_name"],
        "intents": len(document["intents"]),
        "devices": len(document["devices"]),
    }
    if json_out:
        _json_out(summary)
        return
    ch.success(f"wrote {target}")
    ch.dim(
        f"skill “{summary['skill']}” · activation “{summary['activation_name']}” · "
        f"{summary['intents']} intents · {summary['devices']} device names"
    )
    ch.dim(
        "Next: dialogs.yandex.ru/developer → Создать навык → Навык в Алисе → paste these "
        "fields → set the webhook URL."
    )


@app.command("test")
def test(
    utterance: str = typer.Argument(
        ..., help="What you would say after “Алиса, попроси NAVIG …”."
    ),
    locale: str = typer.Option("ru-RU", "--locale", help="Reply language: ru-RU|en-US|fr-FR."),
    payload: str = typer.Option(
        "", "--payload", help="JSON button payload → sends a ButtonPressed request."
    ),
    summary: bool = typer.Option(False, "--summary", help="Human view instead of raw JSON."),
    json_out: bool = typer.Option(False, "--json", help="Raw response JSON (the default)."),
    show_request: bool = typer.Option(
        False, "--show-request", help="Print the constructed request to stderr."
    ),
) -> None:
    """Run one utterance through the handler locally and print the Dialogs response."""
    settings = _settings()
    handler = _handler(settings, _backend(settings))
    if payload.strip():
        try:
            button_payload = json.loads(payload)
        except ValueError:
            _fail("--payload must be JSON", 'example: --payload \'{"intent": "status"}\'')
        if not isinstance(button_payload, dict):
            _fail("--payload must be a JSON object")
        request = build_button_request(button_payload, locale=locale)
    else:
        request = build_request(utterance, locale=locale)
        from navig_alice.intents import parse  # noqa: PLC0415 - local import for clarity

        if parse(utterance) is None:
            sys.stderr.write(
                f"{CMD} test: no local match for {utterance!r} — the handler will answer "
                "with its fallback\n"
            )
    if show_request:
        sys.stderr.write(json.dumps(request, indent=2, ensure_ascii=False) + "\n")
    response = handler.handle(protocol.parse_request(request))
    problems = protocol.validate_response(response)
    if problems:
        sys.stderr.write(f"{CMD} test: invalid response — {', '.join(problems)}\n")
        _fail("the handler produced an invalid Dialogs response")
    if summary:
        _print_summary(response, locale)
        return
    sys.stdout.write(json.dumps(response, indent=2, ensure_ascii=False) + "\n")


def _print_summary(response: dict[str, Any], locale: str) -> None:
    from rich.panel import Panel
    from rich.table import Table

    body = response.get("response") if isinstance(response.get("response"), dict) else {}
    state = response.get("session_state") if isinstance(response.get("session_state"), dict) else {}
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Field", no_wrap=True)
    table.add_column("Value")
    table.add_row("Intent", str(state.get("intent") or "—"))
    table.add_row("Text", str(body.get("text") or "—"))
    table.add_row("TTS", str(body.get("tts") or "—"))
    table.add_row("End session", "yes" if body.get("end_session") else "no")
    buttons = body.get("buttons") or []
    table.add_row(
        "Buttons",
        ", ".join(str(item.get("title")) for item in buttons if isinstance(item, dict)) or "—",
    )
    ch.console.print(table)
    ch.console.print(
        Panel(
            str(body.get("text") or ""),
            title=f"Alice would say ({locale})",
            border_style="cyan",
        )
    )


@app.command("serve")
def serve(
    host: str = typer.Option("", "--host", help="Interface to bind (default: 127.0.0.1)."),
    port: int = typer.Option(0, "--port", help=f"Port to bind (default: {DEFAULT_PORT})."),
    verbose: bool = typer.Option(False, "--verbose", help="Debug-level logging."),
) -> None:
    """Serve the webhook (POST /alice, GET /health) until Ctrl+C."""
    settings = _settings()
    bind_host = (host or settings.host or "127.0.0.1").strip()
    bind_port = port or settings.port or DEFAULT_PORT
    _configure_logging(verbose)
    handler = _handler(settings)
    _warm(handler)
    skill_app = server_mod.AliceApp(settings=settings, handler=handler)
    _print_banner(settings, bind_host, bind_port)
    try:
        status = _serve(
            skill_app,
            bind_host,
            bind_port,
            logging.DEBUG if verbose else logging.INFO,
        )
    except OSError as exc:
        _fail(
            f"couldn't bind {bind_host}:{bind_port}",
            f"{exc} — try --port {bind_port + 1}, or find the running server with "
            f"`{CMD} status`.",
        )
    if status:
        raise typer.Exit(status)
    ch.dim("server stopped")


@app.command("setup")
def setup(json_out: bool = typer.Option(False, "--json")) -> None:
    """Print the exact steps to make “Алиса, попроси NAVIG …” live."""
    settings = _settings()
    steps = setup_steps(settings)
    tunnel = cloudflared_path()
    if json_out:
        _json_out(
            {
                "ok": True,
                "port": settings.port,
                "cloudflared": tunnel or None,
                "skill_id_configured": bool(settings.skill_id),
                "iot_token_configured": settings.iot_configured,
                "steps": [
                    {
                        "step": number,
                        "title": step.title,
                        "commands": list(step.commands),
                        "note": step.note,
                    }
                    for number, step in enumerate(steps, 1)
                ],
            }
        )
        return
    from rich.panel import Panel

    ch.subheader("Make “Алиса, попроси NAVIG …” live")
    ch.dim(
        f"webhook http://{settings.host}:{settings.port}/alice · 4.5 s deadline · "
        f"cloudflared {tunnel or 'NOT FOUND'}"
    )
    for number, step in enumerate(steps, 1):
        ch.console.print(f"\n[bold]{number}. {step.title}[/bold]")
        for command in step.commands:
            ch.console.print(f"   [cyan]{command}[/cyan]")
        if step.note:
            ch.dim(f"   {step.note}")
    ch.console.print(
        Panel(
            f"Verify with [bold]{CMD} status[/bold] and "
            f'[bold]{CMD} test "включи лампу"[/bold].\n'
            "Full detail (protocol, station token, security, production tunnel): "
            "plugins/navig-alice/README.md",
            title="After the steps",
            border_style="green",
        )
    )


@app.command("status")
def status(
    json_out: bool = typer.Option(False, "--json"),
    port: int = typer.Option(0, "--port", help="Port to probe for a running webhook."),
) -> None:
    """Skill id, running webhook, dispatch backend, tunnel, token — one table."""
    settings = _settings()
    probe_port = port or settings.port or DEFAULT_PORT
    probe_host = "127.0.0.1" if settings.host in ("0.0.0.0", "::") else settings.host
    probe = _probe(probe_host, probe_port)
    health = probe.get("health") if probe.get("kind") == "ours" else None
    foreign = probe.get("service") if probe.get("kind") == "foreign" else None
    backend = _backend(settings)
    backends = {verb: backend.available(verb) for verb in ("home", "lights", "tv", "brief")}
    tunnel = cloudflared_path()
    data = {
        "ok": True,
        "version": __version__,
        "skill_id": settings.masked_skill_id(),
        "skill_id_configured": bool(settings.skill_id),
        "webhook_secret_configured": bool(settings.webhook_secret),
        "endpoint": f"http://{probe_host}:{probe_port}{server_mod.ALICE_PATH}",
        "server_running": health is not None,
        "server": health,
        "port_in_use_by": foreign,
        "iot_token": settings.masked_token(),
        "iot_token_configured": settings.iot_configured,
        "backends": backends,
        "cloudflared": tunnel or None,
        "timeout_s": settings.timeout,
    }
    if json_out:
        _json_out(data)
        return

    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Check", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Next step")

    if settings.skill_id:
        table.add_row("Skill id", f"[green]● {settings.masked_skill_id()}[/green]", "—")
    else:
        table.add_row("Skill id", "[dim]○ not pinned[/dim]",
                      "navig config set alice.skill_id <uuid>")
    if health is not None:
        table.add_row("Webhook", f"[green]● running :{probe_port}[/green]",
                      f"{health.get('requests')} request(s)")
    elif foreign:
        table.add_row("Webhook", f"[yellow]✗ port {probe_port} busy[/yellow]",
                      f"{foreign} owns it — use --port {probe_port + 3}")
    else:
        table.add_row("Webhook", "[dim]○ not reachable[/dim]",
                      f"start: navig alice serve --port {probe_port}")
    if settings.iot_configured:
        table.add_row("Yandex IoT token", f"[green]● {settings.masked_token()}[/green]",
                      "navig alice station devices")
    else:
        table.add_row("Yandex IoT token", "[dim]○ not set[/dim]",
                      "setx YANDEX_IOT_TOKEN <token> (station only)")
    table.add_row(
        "Webhook secret",
        "[green]● set[/green]" if settings.webhook_secret else "[dim]○ not set[/dim]",
        "proxy-only lock (optional)" if not settings.webhook_secret else "—",
    )
    table.add_row(
        "Cloudflared",
        "[green]● found[/green]" if tunnel else "[red]✗ missing[/red]",
        "—" if tunnel else "install cloudflared",
    )
    labels = {"home": "navig home", "lights": "navig lights", "tv": "navig tv",
              "brief": "navig brief"}
    for verb, label in labels.items():
        ready = backends.get(verb, False)
        if ready:
            table.add_row(label, "[green]● ready[/green]", "—")
        else:
            next_step = "install its plugin" if verb != "brief" else "optional: brief"
            table.add_row(label, "[dim]○ missing[/dim]", next_step)
    ch.console.print(table)
    if health is not None and not settings.skill_id:
        ch.dim(
            "Next: copy the skill id from the console (Общие сведения) and pin it with "
            "`navig config set alice.skill_id <uuid>`."
        )
    elif health is None:
        ch.dim(
            f"Next: navig alice serve — then `cloudflared tunnel --url "
            f"http://127.0.0.1:{probe_port}` and paste the tunnel URL + /alice into the "
            "console."
        )
    else:
        ch.dim('Next: navig alice test "включи лампу" and navig alice setup.')


# ── navig alice station … ─────────────────────────────────────────────────────


def _client_or_fail(settings: Settings) -> StationClient:
    try:
        return _station_client(settings)
    except StationError as exc:
        _fail(str(exc), "docs: plugins/navig-alice/README.md § Yandex Station")
        raise  # pragma: no cover - _fail always raises


@station_app.command("devices")
def station_devices(json_out: bool = typer.Option(False, "--json")) -> None:
    """Every device in the Yandex smart home, with room, type and online state."""
    settings = _settings()
    client = _client_or_fail(settings)
    try:
        devices = client.devices(refresh=True)
        rooms = client.rooms()
    except StationError as exc:
        _fail(str(exc))
        return
    if json_out:
        _json_out({"ok": True, "count": len(devices), "rooms": rooms, "devices": devices})
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Name")
    table.add_column("Room", no_wrap=True)
    table.add_column("Type", no_wrap=True)
    table.add_column("Online", no_wrap=True)
    table.add_column("Speaker", no_wrap=True)
    for device in devices:
        online = "[green]● online[/green]" if device.get("online") else "[dim]○ offline[/dim]"
        speaker = "[green]●[/green]" if is_speaker(device) else "[dim]—[/dim]"
        table.add_row(
            str(device.get("name") or device.get("id")),
            str(device.get("room") or "—"),
            _short_type(device.get("type")),
            online,
            speaker,
        )
    ch.console.print(table)
    if not devices:
        ch.warning("no devices in the Yandex smart home")
        ch.dim("Link devices in the Дом с Алисой app, then run this again.")
    else:
        ch.dim(
            f"{len(devices)} device(s) · access via https://api.iot.yandex.net/v1.0 · "
            "speak: navig alice station speak \"text\""
        )


@station_app.command("status")
def station_status(
    device: str = typer.Argument(None, help="One device (id, name or unique fragment)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Smart-home overview, or the capability states of one device."""
    settings = _settings()
    client = _client_or_fail(settings)
    try:
        if not device:
            devices = client.devices(refresh=True)
            online = sum(1 for item in devices if item.get("online"))
            rooms = client.rooms()
            payload = {
                "ok": True,
                "count": len(devices),
                "online": online,
                "rooms": rooms,
                "devices": devices,
            }
            if json_out:
                _json_out(payload)
                return
            from rich.table import Table

            table = Table(box=None, show_header=True, padding=(0, 2))
            table.add_column("Name")
            table.add_column("Room", no_wrap=True)
            table.add_column("Online", no_wrap=True)
            table.add_column("Capabilities", no_wrap=True)
            for item in devices:
                table.add_row(
                    str(item.get("name") or item.get("id")),
                    str(item.get("room") or "—"),
                    "online" if item.get("online") else "offline",
                    str(len(item.get("capabilities") or [])),
                )
            ch.console.print(table)
            ch.dim(
                f"smart home: {len(devices)} device(s), {online} online, "
                f"{len(rooms)} room(s) · detail: navig alice station status <device>"
            )
            return
        chosen = client.resolve(device)
        fresh = client.device(str(chosen.get("id")))
    except StationError as exc:
        _fail(str(exc))
        return
    if json_out:
        _json_out({"ok": True, "device": fresh})
        return
    from rich.table import Table

    ch.subheader(str(fresh.get("name") or fresh.get("id")))
    ch.dim(
        f"{_short_type(fresh.get('type'))} · room {fresh.get('room') or '—'} · "
        f"{'online' if fresh.get('online') else 'offline'} · id {fresh.get('id')}"
    )
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Capability", no_wrap=True)
    table.add_column("Instance", no_wrap=True)
    table.add_column("Value")
    for capability in fresh.get("capabilities") or []:
        state = capability.get("state") if isinstance(capability.get("state"), dict) else {}
        table.add_row(
            _short_type(capability.get("type")),
            str(state.get("instance") or "—"),
            _state_value(state),
        )
    for prop in fresh.get("properties") or []:
        state = prop.get("state") if isinstance(prop.get("state"), dict) else {}
        table.add_row(
            f"property: {_short_type(prop.get('type'))}",
            str(state.get("instance") or "—"),
            _state_value(state),
        )
    ch.console.print(table)
    ch.dim(f"Next: navig alice station on|off {fresh.get('id')}")


def _switch(on: bool, device: str, json_out: bool) -> None:
    settings = _settings()
    client = _client_or_fail(settings)
    try:
        chosen = client.resolve(device)
        result = client.set_on_off(str(chosen.get("id")), on)
    except StationError as exc:
        _fail(str(exc))
        return
    payload = {
        "ok": result.ok,
        "device": chosen.get("id"),
        "name": chosen.get("name"),
        "action": "on" if on else "off",
        "result": _result_envelope(result),
    }
    if json_out:
        _json_out(payload)
        if not result.ok:
            raise typer.Exit(1)
        return
    if result.ok:
        ch.success(f"{chosen.get('name') or chosen.get('id')}: {'on' if on else 'off'}")
        return
    _fail(
        f"{chosen.get('name') or chosen.get('id')} did not switch "
        f"{'on' if on else 'off'}: {result.error_message or result.status or 'no status'}",
        f"code {result.error_code}" if result.error_code else "",
    )


@station_app.command("on")
def station_on(
    device: str = typer.Argument(..., help="Device id, name or unique fragment."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Turn one Yandex smart-home device on."""
    _switch(True, device, json_out)


@station_app.command("off")
def station_off(
    device: str = typer.Argument(..., help="Device id, name or unique fragment."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Turn one Yandex smart-home device off."""
    _switch(False, device, json_out)


def _speech_command(mode: str, text: str, device: str, json_out: bool) -> None:
    settings = _settings()
    client = _client_or_fail(settings)
    try:
        target = client.find_speaker(device)
        if mode == "speak":
            result = client.speak(str(target.get("id")), text)
        else:
            result = client.command(str(target.get("id")), text)
    except StationError as exc:
        _fail(str(exc))
        return
    clipped = len(" ".join(str(text).split())) > 100
    payload = {
        "ok": result.ok,
        "device": target.get("id"),
        "name": target.get("name"),
        "mode": mode,
        "clipped": clipped,
        "result": _result_envelope(result),
    }
    if json_out:
        _json_out(payload)
        if not result.ok:
            raise typer.Exit(1)
        return
    if clipped:
        ch.warning("Yandex caps Station speech at 100 characters — sent the first 100")
    if result.ok:
        verb = "Spoke on" if mode == "speak" else "Sent the command to"
        ch.success(f"{verb} {target.get('name') or target.get('id')}.")
        return
    _fail(
        f"{target.get('name') or target.get('id')} did not play it: "
        f"{result.error_message or result.status or 'no status'}",
        f"code {result.error_code}" if result.error_code else "",
    )


@station_app.command("speak")
def station_speak(
    text: str = typer.Argument(..., help="Text the Station should say (≤100 characters)."),
    device: str = typer.Option("", "--device", "-d", help="Station name (default: first)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Say text on a Yandex Station (quasar tts capability)."""
    _speech_command("speak", text, device, json_out)


@station_app.command("command")
def station_command(
    text: str = typer.Argument(..., help="A command the Station should execute."),
    device: str = typer.Option("", "--device", "-d", help="Station name (default: first)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Send a spoken command to a Yandex Station (quasar server_action capability)."""
    _speech_command("command", text, device, json_out)
