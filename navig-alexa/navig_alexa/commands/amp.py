"""Alexa Media Player commands: the unofficial half — login, devices, announce, routines.

Registered onto the main ``navig alexa`` Typer app. Everything that touches
``alexapy`` happens inside :mod:`navig_alexa.amp`, so this module stays a thin,
testable presentation layer: prompts and Rich output in, adapter calls out.

Commands are deliberately blunt about the risk: this logs in as the owner's
Amazon account. Passwords/OTPs are prompted for, never accepted as arguments,
never stored and never printed; the adapter keeps cookies under
``~/.navig/alexa/`` with owner-only permissions.
"""

from __future__ import annotations

import asyncio
import getpass
import os
import sys
from typing import Any, Awaitable

import typer
from navig_sdk import console as ch

from navig_alexa import amp as amp_mod
from navig_alexa import home as home_mod
from navig_alexa.config import Settings

CMD = "navig alexa"
RISK_LINE = (
    "Unofficial integration — Amazon may break or limit it; 2FA/captcha changes break "
    "the login. Cookies are credentials: keep this machine private and revoke from the "
    "Amazon account when done."
)


# ── seams (tests monkeypatch these; no test prompts or touches the network) ─────


def _amps() -> Any:
    return amp_mod


def _settings() -> Settings:
    return Settings.load()


def _run(coro: Awaitable[Any]) -> Any:
    return asyncio.run(coro)


def _ask(message: str, secret: bool = False) -> str:
    if secret:
        if sys.stdin.isatty():
            return getpass.getpass(message)
        return typer.prompt(message, hide_input=True)
    return typer.prompt(message)


def _note(message: str) -> None:
    from rich.markup import escape

    ch.console.print(f"[dim]{escape(str(message))}[/dim]")


def _json_out(data: Any) -> None:
    ch.emit_json(data, ensure_ascii=False)


def _fail(exc: Exception) -> None:
    from rich.markup import escape

    message = exc.args[0] if exc.args else str(exc)
    hint = getattr(exc, "hint", "")
    ch.error(escape(str(message)))
    if hint:
        ch.dim(escape(str(hint)))
    raise typer.Exit(1)


# ── async flows ────────────────────────────────────────────────────────────────


async def _devices_async(domain: str) -> Any:
    amps = _amps()
    login = await amps.open_session(domain=domain)
    try:
        return await amps.fetch_inventory(login)
    finally:
        await amps.aclose(login)


async def _announce_async(
    text: str,
    devices: list[str],
    all_devices: bool,
    method: str,
    domain: str,
) -> Any:
    amps = _amps()
    login = await amps.open_session(domain=domain)
    try:
        return await amps.announce(
            login,
            message=text,
            devices=devices,
            all_devices=all_devices,
            method=method,
        )
    finally:
        await amps.aclose(login)


async def _routines_async(domain: str) -> list[Any]:
    amps = _amps()
    login = await amps.open_session(domain=domain)
    try:
        return await amps.fetch_routines(login)
    finally:
        await amps.aclose(login)


async def _routine_async(name: str, domain: str) -> Any:
    amps = _amps()
    login = await amps.open_session(domain=domain)
    try:
        return await amps.run_routine(login, name)
    finally:
        await amps.aclose(login)


# ── rendering ──────────────────────────────────────────────────────────────────


def _online_cell(online: bool | None) -> str:
    if online is True:
        return "[green]● online[/green]"
    if online is False:
        return "[dim]○ offline[/dim]"
    return "[dim]? unknown[/dim]"


def _echo_table(rows: list[Any]) -> None:
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Echo", no_wrap=True)
    table.add_column("Family", no_wrap=True)
    table.add_column("Online", no_wrap=True)
    table.add_column("Capabilities")
    for row in rows:
        caps = ", ".join(row.capabilities) or "—"
        table.add_row(row.name, row.family or row.device_type or "—", _online_cell(row.online), caps)
    ch.console.print(table)


def _appliance_table(rows: list[Any]) -> None:
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Device", no_wrap=True)
    table.add_column("Type", no_wrap=True)
    table.add_column("Enabled", no_wrap=True)
    table.add_column("Detail")
    for row in rows:
        enabled = (
            "[green]yes[/green]"
            if row.online is True
            else ("[dim]no[/dim]" if row.online is False else "[dim]?[/dim]")
        )
        table.add_row(row.name, row.device_type or "appliance", enabled, row.detail or "—")
    ch.console.print(table)


# ── commands ──────────────────────────────────────────────────────────────────


def login_command(
    email: str = typer.Option("", "--email", help="Amazon account email (prompted when omitted)."),
    domain: str = typer.Option(
        "",
        "--domain",
        help="Amazon marketplace domain (default: alexa.amazon_domain or amazon.com). "
        "French accounts: amazon.fr.",
    ),
    password_env: str = typer.Option(
        "",
        "--password-env",
        help="Read the password from this environment variable instead of prompting.",
    ),
    otp_secret_env: str = typer.Option(
        "",
        "--otp-secret-env",
        help="Read a TOTP shared secret from this env var to auto-fill 2FA.",
    ),
    browser: bool = typer.Option(
        False, "--browser",
        help="Sign in on Amazon's own page: open the printed link in a browser on this machine.",
    ),
    port: int = typer.Option(home_mod.SIGN_IN_PORT, "--port", help="Port of the --browser link."),
    json_out: bool = typer.Option(False, "--json", help="Print a machine-readable summary."),
) -> None:
    """Log in to Amazon for Alexa Media Player (interactive; 2FA/OTP supported)."""
    amps = _amps()
    settings = _settings()
    stored = amps.stored_session()
    default_domain = stored.domain if stored is not None else settings.amazon_domain
    try:
        resolved_domain = amps.validate_domain(domain or default_domain)
    except amps.AmpError as exc:
        _fail(exc)
    if not email:
        email = typer.prompt("Amazon account email")
    if browser:
        _login_done(_sign_in(email, resolved_domain, port), json_out)
        return
    password = ""
    try:
        if password_env:
            password = os.environ.get(password_env, "")
            if not password:
                _fail(
                    amps.AmpLoginFailed(
                        f"environment variable {password_env} is empty",
                        "set it for this command only; the password is never stored",
                    )
                )
        else:
            if not sys.stdin.isatty():
                _fail(
                    amps.AmpLoginFailed(
                        "a password is required for the first login",
                        "run this interactively, or pass --password-env NAME",
                    )
                )
            password = getpass.getpass("Amazon password (not stored, not printed): ")
        otp_secret = os.environ.get(otp_secret_env, "") if otp_secret_env else ""
        result = _run(
            amps.login_interactive(
                email=email,
                password=password,
                domain=resolved_domain,
                ask=_ask,
                note=_note,
                otp_secret=otp_secret,
            )
        )
    except amps.AmpError as exc:
        _fail(exc)
    except KeyboardInterrupt:
        ch.warning("login cancelled")
        raise typer.Exit(1) from None
    finally:
        password = ""
    _login_done(result, json_out)


def _sign_in(email: str, domain: str, port: int) -> Any:
    def link(url: str) -> None:
        typer.echo(f"Open this link and sign in to Amazon: {url}", err=True)

    try:
        return _run(home_mod.sign_in(email, domain, note=link, port=port))
    except amp_mod.AmpError as exc:
        _fail(exc)
    except KeyboardInterrupt:
        ch.warning("login cancelled")
        raise typer.Exit(1) from None


def _login_done(result: Any, json_out: bool) -> None:
    amps = _amps()
    if json_out:
        _json_out(result.as_dict())
        return
    from rich.panel import Panel

    ch.console.print(
        Panel(
            f"[green]Logged in as[/green] {amps.masked_email(result.email)} "
            f"([cyan]{result.domain}[/cyan])\n"
            f"Echo devices: {result.echo_count} · smart-home appliances: {result.smart_home_count}\n"
            f"Session: {amps.session_status()['session_dir']} (owner-only files)\n\n"
            f"[green]Next[/green] navig alexa devices  ·  "
            f'navig alexa announce "Dinner is ready" --all  ·  navig alexa routines',
            title="Alexa Media Player",
            border_style="green",
        )
    )
    if result.inventory_error:
        from rich.markup import escape

        ch.warning(f"logged in, but the device list could not be read: {escape(result.inventory_error)}")
    ch.dim(RISK_LINE)


def devices_command(
    json_out: bool = typer.Option(False, "--json"),
    domain: str = typer.Option("", "--domain"),
) -> None:
    """List every Echo device and every Alexa smart-home appliance on the account."""
    try:
        inventory = _run(_devices_async(domain))
    except amp_mod.AmpError as exc:
        _fail(exc)
    if json_out:
        _json_out(inventory.as_dict())
        return
    ch.success(
        f"{len(inventory.echos)} Echo device(s) · "
        f"{len(inventory.appliances)} smart-home appliance(s)"
    )
    if inventory.echos:
        _echo_table(inventory.echos)
    else:
        ch.warning("no Echo devices answered for this account")
    if inventory.appliances:
        ch.console.print()
        _appliance_table(inventory.appliances)
    if inventory.smart_home_error:
        from rich.markup import escape

        ch.warning(escape(inventory.smart_home_error))
        ch.dim(
            "Echo devices are still listed. For appliances NAVIG can actually control, "
            "import them from Home Assistant: navig home import --from ha"
        )
    ch.dim(
        'next: navig alexa announce "Dinner is ready" --all  ·  navig alexa routines'
    )


def announce_command(
    text: str = typer.Argument(..., help="The sentence to speak on the Echo speaker(s)."),
    device: list[str] | None = typer.Option(
        None, "--device", help="Echo name or serial (repeatable). Default: one online Echo."
    ),
    all_: bool = typer.Option(False, "--all", help="Every online Echo speaker."),
    method: str = typer.Option(
        "announce", "--method", help="announce (beeps, Show display) or tts (silent)."
    ),
    domain: str = typer.Option("", "--domain"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Speak through Echo speakers one at a time, reporting each device separately."""
    devices = [value for value in (device or []) if value.strip()]
    if all_ and devices:
        _fail(
            amp_mod.AmpError(
                "--all and --device are mutually exclusive",
                "use --all for every online Echo, or --device <name> once per speaker",
            )
        )
    if not all_ and not devices:
        ch.dim(
            "no --device given: announcing on one online Echo (use --all for every speaker)"
        )
    try:
        result = _run(_announce_async(text, devices, all_, method, domain))
    except amp_mod.AmpError as exc:
        _fail(exc)
    if json_out:
        _json_out(result.as_dict())
        if not result.ok:
            raise typer.Exit(1)
        return
    for row in result.rows:
        if row.ok:
            ch.success(f"{row.device} — announcement sent")
        else:
            ch.error(f"{row.device} — {row.error or 'announcement failed'}")
    ch.dim(
        "Amazon accepted the request per speaker; it does not expose a separate delivery "
        "confirmation over this API."
    )
    if not result.ok:
        raise typer.Exit(1)


def routines_command(
    json_out: bool = typer.Option(False, "--json"),
    domain: str = typer.Option("", "--domain"),
) -> None:
    """List the Alexa routines (automations) this account exposes."""
    try:
        routines = _run(_routines_async(domain))
    except amp_mod.AmpError as exc:
        _fail(exc)
    if json_out:
        _json_out({"ok": True, "count": len(routines), "routines": [row.as_dict() for row in routines]})
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Routine", no_wrap=True)
    table.add_column("Voice phrase")
    table.add_column("Trigger", no_wrap=True)
    for row in routines:
        table.add_row(row.name, row.utterance or "[dim]— (no voice trigger)[/dim]", row.trigger or "—")
    ch.console.print(table)
    ch.dim(f"{len(routines)} routine(s) · next: navig alexa routine <name>")
    ch.dim(
        "Only utterance-triggered routines can be started by alexapy; schedule/sensor "
        "routines must run from the Alexa app."
    )


def routine_command(
    name: str = typer.Argument(..., help="Routine name or its exact voice phrase."),
    domain: str = typer.Option("", "--domain"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Start one Alexa routine (utterance-triggered routines only — see the README)."""
    try:
        result = _run(_routine_async(name, domain))
    except amp_mod.AmpError as exc:
        _fail(exc)
    if json_out:
        _json_out(result.as_dict())
        return
    ch.success(f"Routine started: {result.name} (" + f'“{result.utterance}”' + ")")


def tell_command(
    text: str = typer.Argument(..., help="What you would say after “Alexa, …”."),
    device: str = typer.Option("", "--device", help="Echo name or serial. Default: an online Echo."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Give Alexa a command in words, in the language your Echo speaks."""
    try:
        echo = home_mod.run(lambda login: home_mod.tell(login, text, device))
    except amp_mod.AmpError as exc:
        _fail(exc)
    if json_out:
        _json_out({"ok": True, "device": echo, "text": text})
        return
    ch.success(f"told {echo}")
    ch.dim("Amazon accepts the words; it does not report what they did.")


def register(app: typer.Typer) -> None:
    """Attach the Alexa Media Player commands to the main ``navig alexa`` app."""
    app.command("login")(login_command)
    app.command("devices")(devices_command)
    app.command("announce")(announce_command)
    app.command("tell")(tell_command)
    app.command("routines")(routines_command)
    app.command("routine")(routine_command)
