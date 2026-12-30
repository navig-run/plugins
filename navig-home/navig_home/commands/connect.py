"""`navig home connect` — link a brand's account, and bring in its devices."""

from __future__ import annotations

import asyncio
import os
import sys

import typer
from navig_sdk import console as ch

from navig_home import accounts
from navig_home.commands._common import esc, fail, json_out as _emit_json
from navig_home.errors import HomeError, NotConfigured, UsageError
from navig_home.providers import alexa


def _ask(chosen: accounts.Brand, given: dict[str, str]) -> dict[str, str]:
    """The missing fields: from ``NAVIG_HOME_<FIELD>``, else asked for."""
    values = dict(given)
    asking = sys.stdin.isatty()
    for item in chosen.fields:
        value = values.get(item.name) or os.environ.get(f"NAVIG_HOME_{item.name.upper()}", "")
        if not value and asking:
            choices = f" ({', '.join(item.choices)})" if item.choices else ""
            value = typer.prompt(f"{item.label}{choices}", default=item.default or None,
                                 hide_input=item.secret)
        values[item.name] = value or item.default
    return values


def _alexa(email: str, domain: str) -> None:
    if alexa.signed_in() and not email:
        return
    if not email and sys.stdin.isatty():
        email = typer.prompt("Amazon account email")
    home = alexa._home()
    from navig_alexa.amp import AmpError  # noqa: PLC0415 - optional, checked by _home()

    def link(url: str) -> None:
        typer.echo(f"Open this link on this machine and sign in to Amazon: {url}", err=True)

    try:
        asyncio.run(home.sign_in(email, domain, note=link))
    except AmpError as exc:
        raise NotConfigured(str(exc), exc.hint) from exc


def _overview(json_out: bool) -> None:
    rows = accounts.overview()
    if json_out:
        _emit_json({"ok": True, "brands": rows})
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    for column in ("Brand", "Name", "Account", "What to do"):
        table.add_column(column, no_wrap=column != "What to do")
    for row in rows:
        state = ("[green]● connected[/green]" if row["connected"]
                 else "[dim]no account needed[/dim]" if row["local"] else "[dim]○ —[/dim]")
        table.add_row(row["brand"], esc(row["title"]), state,
                      "—" if row["connected"] else esc(row["steps"]))
    ch.console.print(table)
    ch.dim("connect one: navig home connect <brand>")


def connect_cmd(
    brand: str = typer.Argument("", help="govee, tv, alexa, tuya, vesync or lg. Empty: list them."),
    email: str = typer.Option("", "--email", help="Account email (alexa, vesync)."),
    region: str = typer.Option("", "--region", help="Tuya data centre: eu, us, in, cn…"),
    country: str = typer.Option("", "--country", help="Two-letter country (lg, vesync)."),
    domain: str = typer.Option("amazon.com", "--domain", help="Your Amazon site, e.g. amazon.fr."),
    forget: bool = typer.Option(False, "--forget", help="Forget this account's details."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Connect a brand and add its devices. Secrets are asked for, never typed as options."""
    if not brand:
        _overview(json_out)
        return
    try:
        chosen = accounts.brand(brand)
        if forget:
            gone = accounts.disconnect(chosen.id)
            if json_out:
                _emit_json({"ok": True, "brand": chosen.id, "forgotten": gone})
            else:
                ch.success(f"forgot the {chosen.title} account ({len(gone)} detail(s))")
            return
        if not chosen.fields and chosen.id != "alexa":
            raise UsageError(f"{chosen.title}: no account is needed",
                             f"{chosen.steps} Then: navig home find")
        if chosen.id == "alexa":
            _alexa(email, domain)
        result = accounts.connect(chosen.id, _ask(chosen, {
            "username": email, "region": region, "country": country.upper()}))
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json({"ok": True, **result.as_dict()})
        return
    ch.success(f"{esc(chosen.title)} connected · {len(result.added)} device(s) added, "
               f"{len(result.updated)} refreshed")
    for device in result.added:
        ch.info(f"{esc(device.name)} ({device.kind})")
    if result.away:
        ch.warning("not on a network this machine sees: " + esc(", ".join(result.away)))
    if result.others:
        ch.dim("left alone: " + esc(", ".join(result.others[:12])))
    ch.dim("see them: navig home status")
