"""navig alexa — an official Alexa Custom Skill hosted by NAVIG itself.

Amazon exposes no personal device API and Echo firmware cannot be reflashed. The
honest, powerful path is an official Custom Skill: this plugin serves the skill
endpoint, verifies Amazon's signatures, generates the interaction model and
prints the exact console/tunnel runbook.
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

from navig_alexa import __version__, amp as amp_mod, model as model_mod, server as server_mod
from navig_alexa.backend import Backend
from navig_alexa.commands import amp as _amp_commands
from navig_alexa.config import Settings, is_loopback_host
from navig_alexa.handler import SkillHandler
from navig_alexa.setup_steps import cloudflared_path, setup_steps
from navig_alexa.testkit import LOCAL_APP_ID, build_intent_request
from navig_alexa.utterance import parse
from navig_alexa.verify import RequestVerifier

CMD = "navig alexa"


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
    name="alexa",
    help=(
        "Run the official Alexa Custom Skill for NAVIG, and — optionally — the unofficial "
        "Alexa Media Player integration (device list, announcements, routines)."
    ),
    no_args_is_help=True,
    add_completion=False,
)

DEFAULT_PORT = 8787


# ── seams (monkeypatched by the tests, so no test spawns navig or binds a port) ──


def _settings() -> Settings:
    return Settings.load()


def _backend(settings: Settings) -> Backend:
    return Backend(settings=settings)


def _handler(settings: Settings, backend: Backend | None = None) -> SkillHandler:
    return SkillHandler(backend=backend, settings=settings)


def _warm(handler: SkillHandler) -> None:
    """Probe the dispatch verbs once at startup so the first utterance is fast.

    ``Backend.available`` is cached; without a warm-up the first voice command pays
    for probing ``navig home``/``lights``/``tv`` before it acts.
    """
    try:
        backend = handler.backend
        for verb in ("home", "lights", "tv", "brief"):
            backend.available(verb)
    except Exception:  # noqa: BLE001 - a warm-up must never prevent the server from starting
        logging.getLogger(__name__).debug("backend warm-up skipped", exc_info=True)


def _serve(skill_app: server_mod.SkillApp, host: str, port: int, log_level: int) -> int:
    return server_mod.serve(host, port, skill_app, log_level=log_level)


def _probe(host: str, port: int, timeout: float = 0.6) -> dict[str, Any]:
    """What (if anything) answers on that port: our skill, someone else, or nothing."""
    url = f"http://{host}:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - loopback URL
            data = json.loads(response.read(65536).decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return {"kind": "down"}
    if isinstance(data, dict) and data.get("service") == "navig-alexa":
        return {"kind": "ours", "health": data}
    service = data.get("service") if isinstance(data, dict) else None
    return {"kind": "foreign", "service": str(service or "another service")}


# ── shared output helpers ──────────────────────────────────────────────────────


def _json_out(data: Any) -> None:
    ch.emit_json(data, ensure_ascii=False)


def _fail(message: str, hint: str = "") -> None:
    from rich.markup import escape

    ch.error(escape(str(message)))
    if hint:
        ch.dim(escape(str(hint)))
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
    logging.getLogger("navig_alexa").setLevel(level)


def _warn_no_verify() -> None:
    from rich.panel import Panel

    ch.console.print(
        Panel(
            "[bold red]SIGNATURE VERIFICATION IS DISABLED[/bold red]\n"
            "Anyone who can reach this port can drive your home devices.\n"
            "Use [bold]--no-verify[/bold] only for local development traffic.\n"
            "Never expose this server through a tunnel, port-forward or firewall rule\n"
            "while verification is off. Run [bold]navig alexa serve[/bold] without the flag\n"
            "for the real endpoint.",
            title="DANGER",
            border_style="red",
        )
    )


def _print_banner(
    settings: Settings, host: str, port: int, *, verification: bool
) -> None:
    from rich.panel import Panel

    tunnel = cloudflared_path() or "cloudflared"
    skill = settings.masked_skill_id() if settings.skill_id else "not configured (set alexa.skill_id to pin it)"
    lines = [
        f"[bold]Skill endpoint[/bold]  http://{host}:{port}{server_mod.ALEXA_PATH}",
        f"[bold]Health[/bold]          http://{host}:{port}{server_mod.HEALTH_PATH}",
        f"[bold]Verification[/bold]    {'on — Amazon signature, 150 s window, skill id' if verification else 'OFF — local testing only'}",
        f"[bold]Skill id[/bold]        {skill}",
        f"[bold]Tunnel[/bold]          {tunnel} tunnel --url http://127.0.0.1:{port}",
        f"[bold]Next[/bold]            console endpoint = https://<tunnel-host>{server_mod.ALEXA_PATH}",
    ]
    ch.console.print(Panel("\n".join(lines), title="navig-alexa — official Alexa Custom Skill", border_style="cyan"))


# ── commands ───────────────────────────────────────────────────────────────────


@app.command("model")
def model(
    out: Path | None = typer.Option(
        None, "--out", "-o", help="Write the interaction model JSON to this file."
    ),
    invocation: str = typer.Option(
        "", "--invocation", help="Invocation name override (default: config or “navig”)."
    ),
    json_out: bool = typer.Option(
        False, "--json", help="With --out, print a machine-readable summary."
    ),
) -> None:
    """Generate the Interaction Model JSON for the Alexa Developer Console."""
    settings = _settings()
    name = (invocation or settings.invocation_name or "navig").strip()
    devices = _backend(settings).inventory()
    document = model_mod.build_interaction_model(invocation_name=name, devices=devices)
    problems = model_mod.validate_model(document)
    if problems:
        _fail("the generated interaction model is invalid", "; ".join(problems))
    rendered = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    if out is None:
        sys.stdout.write(rendered)
        return
    target = _typed_path(out)
    try:
        _write_text(target, rendered)
    except OSError as exc:
        _fail(f"couldn't write {target}", str(exc))
    language = document["interactionModel"]["languageModel"]
    device_values = len(language["types"][0]["values"])
    summary = {
        "ok": True,
        "path": str(target),
        "invocation_name": language["invocationName"],
        "intents": len(language["intents"]),
        "device_values": device_values,
        "inventory_devices": len(devices),
    }
    if json_out:
        _json_out(summary)
        return
    ch.success(f"wrote {target}")
    ch.dim(
        f"invocation “{language['invocationName']}” · {summary['intents']} intents · "
        f"{device_values} device names ({len(devices)} from the home inventory)"
    )
    ch.dim(
        "Next: Developer Console → Build → Interaction Model → JSON Editor → paste → "
        "Save Model → Build Model."
    )


@app.command("test")
def test(
    utterance: str = typer.Argument(
        ..., help="What you would say after “Alexa, ask NAVIG …”."
    ),
    intent: str = typer.Option(
        "", "--intent", help="Force an intent name instead of matching the utterance."
    ),
    slot: list[str] | None = typer.Option(
        None, "--slot", help="name=value (repeatable); overrides the matched slots."
    ),
    show_request: bool = typer.Option(
        False, "--show-request", help="Print the constructed Alexa request to stderr."
    ),
) -> None:
    """Run one utterance through the handler locally and print the Alexa response JSON."""
    settings = _settings()
    handler = _handler(settings, _backend(settings))
    parsed = parse(utterance)
    forced = intent.strip()
    intent_name = forced or (parsed.intent if parsed else "AMAZON.FallbackIntent")
    slots: dict[str, str] = {} if forced else dict(parsed.slots if parsed else {})
    for entry in slot or []:
        key, separator, value = entry.partition("=")
        if not separator or not key.strip():
            _fail(f"bad --slot {entry!r}", "use --slot device=desk lamp")
        slots[key.strip()] = value.strip()
    if parsed is None and not forced:
        sys.stderr.write(
            f"{CMD} test: no local match for {utterance!r} — sent as AMAZON.FallbackIntent\n"
        )
    request = build_intent_request(
        intent_name,
        slots,
        application_id=settings.skill_id or LOCAL_APP_ID,
    )
    if show_request:
        sys.stderr.write(json.dumps(request, indent=2) + "\n")
    response = handler.handle(request)
    sys.stdout.write(json.dumps(response, indent=2, ensure_ascii=False) + "\n")


@app.command("serve")
def serve(
    host: str = typer.Option("", "--host", help="Interface to bind (default: 127.0.0.1)."),
    port: int = typer.Option(0, "--port", help=f"Port to bind (default: {DEFAULT_PORT})."),
    no_verify: bool = typer.Option(
        False, "--no-verify", help="Disable Amazon signature verification (local testing only)."
    ),
    force: bool = typer.Option(
        False, "--force", help="Allow --no-verify on a non-loopback address. Dangerous."
    ),
    verbose: bool = typer.Option(False, "--verbose", help="Debug-level logging."),
) -> None:
    """Serve the skill endpoint (POST /alexa, GET /health) until Ctrl+C."""
    settings = _settings()
    bind_host = (host or settings.host or "127.0.0.1").strip()
    bind_port = port or settings.port or DEFAULT_PORT
    if no_verify and not is_loopback_host(bind_host) and not force:
        _fail(
            "refusing to disable signature verification on a public interface",
            f"bind address {bind_host} is not loopback; --force exists only for an isolated lab",
        )
    _configure_logging(verbose)
    if no_verify:
        _warn_no_verify()
    verifier = None if no_verify else RequestVerifier(expected_skill_id=settings.skill_id)
    handler = _handler(settings)
    _warm(handler)
    skill_app = server_mod.SkillApp(
        settings=settings,
        handler=handler,
        verifier=verifier,
    )
    _print_banner(settings, bind_host, bind_port, verification=not no_verify)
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
    """Print the exact steps to make “Alexa, ask NAVIG …” live."""
    settings = _settings()
    steps = setup_steps(settings)
    if json_out:
        _json_out(
            {
                "ok": True,
                "port": settings.port,
                "cloudflared": cloudflared_path() or None,
                "steps": [
                    {
                        "step": number,
                        "title": step.title,
                        "commands": list(step.commands),
                        "note": step.note,
                        "warning": step.warning,
                    }
                    for number, step in enumerate(steps, 1)
                ],
            }
        )
        return
    from rich.markup import escape
    from rich.panel import Panel

    ch.subheader("Make “Alexa, ask NAVIG …” live")
    ch.dim(
        f"endpoint http://{settings.host}:{settings.port}/alexa · verification required · "
        f"cloudflared {cloudflared_path() or 'NOT FOUND'}"
    )
    for number, step in enumerate(steps, 1):
        ch.console.print(f"\n[bold]{number}. {escape(step.title)}[/bold]")
        for command in step.commands:
            ch.console.print(f"   [cyan]{escape(command)}[/cyan]")
        if step.note:
            ch.dim(f"   {escape(step.note)}")
        if step.warning:
            ch.console.print(f"   [yellow]⚠ {escape(step.warning)}[/yellow]")
    ch.console.print(
        Panel(
            f"Verify with [bold]{CMD} status[/bold] and "
            f'[bold]{CMD} test "turn on the desk lamp"[/bold].\n'
            "Full detail (security, Home Assistant bridge, production tunnel): "
            "plugins/navig-alexa/README.md",
            title="After the steps",
            border_style="green",
        )
    )


@app.command("status")
def status(
    json_out: bool = typer.Option(False, "--json"),
    port: int = typer.Option(0, "--port", help="Port to probe for a running server."),
) -> None:
    """Skill id, running server, dispatch backend, tunnel — one table."""
    settings = _settings()
    probe_port = port or settings.port or DEFAULT_PORT
    probe_host = "127.0.0.1" if settings.host in ("0.0.0.0", "::") else settings.host
    probe = _probe(probe_host, probe_port)
    health = probe.get("health") if probe.get("kind") == "ours" else None
    foreign = probe.get("service") if probe.get("kind") == "foreign" else None
    backend = _backend(settings)
    backends = {verb: backend.available(verb) for verb in ("home", "lights", "tv", "brief")}
    tunnel = cloudflared_path()
    alexa_media = amp_mod.session_status()
    data = {
        "ok": True,
        "version": __version__,
        "skill_id": settings.masked_skill_id(),
        "skill_id_configured": bool(settings.skill_id),
        "invocation_name": settings.invocation_name,
        "endpoint": f"http://{probe_host}:{probe_port}{server_mod.ALEXA_PATH}",
        "server_running": health is not None,
        "server": health,
        "port_in_use_by": foreign,
        "verification": None if health is None else health.get("verification"),
        "backends": backends,
        "cloudflared": tunnel or None,
        "home_assistant_configured": bool(settings.ha_url and settings.ha_token),
        "alexa_media": alexa_media,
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
        table.add_row(
            "Skill id",
            "[dim]○ not set[/dim]",
            "navig config set alexa.skill_id <id>",
        )
    if health is not None:
        verify = (
            "verification on"
            if health.get("verification")
            else "[yellow]verification OFF[/yellow]"
        )
        table.add_row("Server", f"[green]● running :{probe_port}[/green]", verify)
    elif foreign:
        table.add_row(
            "Server",
            f"[yellow]✗ port {probe_port} busy[/yellow]",
            f"{foreign} owns it — use --port {probe_port + 3}",
        )
    else:
        table.add_row(
            "Server",
            "[dim]○ not reachable[/dim]",
            f"start: navig alexa serve --port {probe_port}",
        )
    table.add_row(
        "Cloudflared",
        "[green]● found[/green]" if tunnel else "[red]✗ missing[/red]",
        "—" if tunnel else "install cloudflared",
    )
    labels = {
        "home": "navig home",
        "lights": "navig lights",
        "tv": "navig tv",
        "brief": "navig brief",
    }
    for verb, label in labels.items():
        ready = backends.get(verb, False)
        table.add_row(
            label,
            "[green]● ready[/green]" if ready else "[dim]○ missing[/dim]",
            "—" if ready else "install its plugin",
        )
    table.add_row(
        "Home Assistant",
        "[green]● configured[/green]"
        if data["home_assistant_configured"]
        else "[dim]○ not set[/dim]",
        "speak fallback" if data["home_assistant_configured"] else "optional, for speak",
    )
    if not alexa_media["alexapy_installed"]:
        table.add_row(
            "Alexa Media Player",
            "[dim]○ alexapy missing[/dim]",
            'pip install "navig-alexa\\[alexa]"',
        )
    elif not alexa_media["logged_in"]:
        table.add_row(
            "Alexa Media Player",
            "[dim]○ not logged in[/dim]",
            "navig alexa login",
        )
    else:
        counts = (
            f"{alexa_media['echo_count']} Echos · {alexa_media['smart_home_count']} appliances"
            if alexa_media.get("echo_count") is not None
            else "device count unknown"
        )
        verified = alexa_media.get("last_verified_at")
        next_step = f"verify: navig alexa devices ({counts})"
        if verified:
            next_step = f"last verified {str(verified)[:19]} · {counts}"
        table.add_row(
            "Alexa Media Player",
            "[green]● session stored[/green]",
            next_step,
        )
    ch.console.print(table)
    if alexa_media["logged_in"]:
        ch.dim(
            "Alexa Media Player is unofficial: Amazon may break or limit it. Revoke by "
            f"deleting {alexa_media['session_dir']} and changing the Amazon password."
        )
    if foreign:
        ch.dim(
            f"Port {probe_port} is serving {foreign}. Run `navig alexa serve --port "
            f"{probe_port + 3}` and open the tunnel to that port."
        )
    elif health is None:
        ch.dim(
            f"Next: navig alexa serve — then `cloudflared tunnel --url "
            f"http://127.0.0.1:{probe_port}`."
        )
    elif not settings.skill_id:
        ch.dim(
            "Next: copy the Skill ID from the Developer Console and set alexa.skill_id "
            "so only your skill can call NAVIG."
        )
    else:
        ch.dim(
            'Next: navig alexa test "turn on the desk lamp" and navig alexa setup '
            "for the console steps."
        )


@app.command("speak")
def speak(
    text: str = typer.Argument(..., help="Text to speak through the home speakers."),
    room: str = typer.Option("", "--room", help="Optional room/area name."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Speak through navig-home (or Home Assistant notify) — and say honestly if it did not."""
    settings = _settings()
    outcome = _backend(settings).speak(text, room)
    payload = {"ok": outcome.ok, "speech": outcome.speech, "detail": outcome.detail}
    if json_out:
        _json_out(payload)
        if not outcome.ok:
            raise typer.Exit(1)
        return
    if outcome.ok:
        ch.success(outcome.speech)
        if outcome.detail:
            ch.dim(outcome.detail)
        return
    ch.error(outcome.speech)
    if outcome.detail:
        ch.dim(outcome.detail)
    raise typer.Exit(1)


# Alexa Media Player commands (the optional `alexapy` extra) — login, devices,
# announce, routines, routine. Registered here so they share `navig alexa`.
_amp_commands.register(app)
