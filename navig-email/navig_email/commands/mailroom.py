"""``navig mailroom`` — deploy the mailroom Worker into your own Cloudflare account.

This is the user-facing half of :mod:`navig_email.mailroom_edge`: one command scaffolds a
Worker from the shipped template, one deploys it, one points a domain at it, and one reads
its health. Nothing here touches NAVIG's own account, database or worker ids.
"""

from __future__ import annotations

import secrets as py_secrets
from pathlib import Path
from typing import Annotated

import typer

from navig_sdk import console as ch
from rich.table import Table

mailroom_app = typer.Typer(
    help="Deploy the NAVIG mailroom Worker on your own Cloudflare account (template, deploy, routes).",
    no_args_is_help=True,
)

CMD = "navig mailroom"


def _fail(exc: Exception) -> None:
    from navig_email.mailroom_edge import MailroomEdgeError

    if isinstance(exc, MailroomEdgeError):
        ch.error(str(exc))
    else:  # pragma: no cover — an unexpected failure still gets one clean line
        ch.error(f"{type(exc).__name__}: {exc}")
    raise typer.Exit(1)


@mailroom_app.command("init")
def cmd_init(
    directory: Annotated[Path, typer.Argument(help="Where to write the Worker (created if missing)")],
    domain: Annotated[str, typer.Option("--domain", help="The domain whose mail the Worker receives")] = "",
    forward_to: Annotated[str, typer.Option("--forward-to", help="The mailbox every message is forwarded to")] = "",
    worker_name: Annotated[str, typer.Option("--worker-name", help="Cloudflare Worker script name")] = "navig-mailroom",
    default_from: Annotated[str, typer.Option("--default-from", help="Address the Worker sends as")] = "",
    default_from_name: Annotated[str, typer.Option("--default-from-name", help="Display name for that address")] = "NAVIG mailroom",
    notify_aliases: Annotated[str, typer.Option("--notify-aliases", help="Comma list of aliases that also buzz Telegram")] = "",
    force: Annotated[bool, typer.Option("--force", help="Write into a non-empty directory")] = False,
) -> None:
    """Write the Worker template into a directory you own, with your domain filled in."""
    from navig_email import mailroom_edge as M

    if not domain:
        ch.warning("no --domain yet — fill DOMAIN in wrangler.jsonc before deploying")
    values = M.TemplateVars(
        worker_name=worker_name,
        domain=domain,
        forward_to=forward_to,
        default_from=default_from or (f"mailroom@{domain}" if domain else ""),
        default_from_name=default_from_name,
        notify_aliases=notify_aliases,
    )
    try:
        written = M.scaffold(directory.expanduser().resolve(), values, force=force)
    except Exception as exc:  # noqa: BLE001 — reported as one line
        _fail(exc)
        return
    ch.success(f"Worker template written to {directory} ({len(written)} files)")
    ch.info(f"Next: `{CMD} deploy {directory}` — then `{CMD} rules <domain> --to {forward_to or 'you@example.com'}`")


@mailroom_app.command("deploy")
def cmd_deploy(
    directory: Annotated[Path, typer.Argument(help="The directory `mailroom init` wrote")],
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Bundle without uploading")] = False,
) -> None:
    """Install the Worker's dependencies and deploy it (wrangler does the auth)."""
    from navig_email import mailroom_edge as M

    target = directory.expanduser().resolve()
    try:
        result = M.deploy(target, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    tail = "\n".join(result.output.strip().splitlines()[-12:])
    if result.ok:
        ch.success(("Bundled (dry run) " if dry_run else "Worker deployed ") + f"from {target}")
        for line in tail.splitlines():
            ch.info(line)
    else:
        ch.error(f"wrangler deploy failed (exit {result.returncode})")
        if tail:
            console_block(tail)
    for note in result.notes:
        ch.info(note)
    if not result.ok:
        raise typer.Exit(1)


def console_block(text: str) -> None:
    """Print a command's own output without pretending it is a NAVIG message."""
    from rich.syntax import Syntax

    ch.console.print(Syntax(text, "text", theme="ansi_dark", word_wrap=True))


@mailroom_app.command("rules")
def cmd_rules(
    zone: Annotated[str, typer.Argument(help="The domain in your Cloudflare account, e.g. example.com")],
    to: Annotated[str, typer.Option("--to", help="Forward every routed address to this verified mailbox")] = "",
    worker: Annotated[str, typer.Option("--worker", help="Send mail to this Worker script instead")] = "",
    address: Annotated[str, typer.Option("--address", help="Route only this address (required with --worker)")] = "",
) -> None:
    """Point a domain's catch-all at a mailbox, or one address at the Worker."""
    from navig_email import mailroom_edge as M

    if not to and not worker:
        ch.error("pass --to <mailbox>, or --worker <script> with --address <alias@domain>")
        raise typer.Exit(1)
    if worker and not address:
        ch.error(
            "Cloudflare allows only forward|drop on the catch-all; pass --address <alias@domain> "
            "to route one address to the Worker"
        )
        raise typer.Exit(1)
    try:
        if worker:
            code, output = M.create_rule(zone, address, worker=worker)
            where = f"worker {worker} (only {address})"
        else:
            code, output = M.catch_all(zone, destination=to)
            where = f"forward {to} (catch-all)"
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    tail = "\n".join(output.strip().splitlines()[-8:])
    if code == 0:
        ch.success(f"{zone} → {where}")
        if tail:
            console_block(tail)
        return
    ch.error(f"routing update failed (exit {code})")
    if tail:
        console_block(tail)
    raise typer.Exit(1)


@mailroom_app.command("status")
def cmd_status(
    url: Annotated[str, typer.Argument(help="The deployed Worker URL (https://<name>.<subdomain>.workers.dev)")],
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """Read the Worker's own /health report."""
    from navig_email import mailroom_edge as M

    try:
        info = M.health(url)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if json_out:
        ch.console.print_json(data=info)
        return
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("Field", style="dim", no_wrap=True)
    table.add_column("Value")
    for label, value in M.health_rows(info):
        table.add_row(label, value)
    ch.console.print(table)
    ch.info(f"Open {url.rstrip('/')}/health any time; /events needs the READ_TOKEN secret.")


@mailroom_app.command("secrets")
def cmd_secrets(
    directory: Annotated[Path, typer.Argument(help="The directory `mailroom init` wrote")],
    values: Annotated[bool, typer.Option("--values", help="Upload whatever the vault holds for this install")] = True,
    read_token: Annotated[bool, typer.Option("--read-token", help="Also mint a READ_TOKEN for /events")] = False,
) -> None:
    """Upload the Worker's secrets from the vault (Telegram, /events read key)."""
    from navig_email import mailroom_edge as M
    from navig_email import edge as E

    target = directory.expanduser().resolve()
    payload: dict[str, str] = {}
    if values:
        for label, name in (
            ("telegram/bot_token", "TELEGRAM_BOT_TOKEN"),
            ("telegram/chat_id", "TELEGRAM_CHAT_ID"),
        ):
            held = str(E._vault_secret(label) or "").strip()  # noqa: SLF001
            if held:
                payload[name] = held
    if read_token:
        payload["READ_TOKEN"] = py_secrets.token_urlsafe(24)
    if not payload:
        ch.warning("nothing to upload — store cloudflare/telegram secrets in the vault, or pass --read-token")
        return
    try:
        code, output = M.put_secrets(target, payload)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    names = ", ".join(sorted(payload))
    if code == 0:
        ch.success(f"uploaded {names}")
        if "READ_TOKEN" in payload:
            ch.info("READ_TOKEN generated — store it if you plan to call /events: " + payload["READ_TOKEN"])
        return
    ch.error(f"wrangler secret bulk failed (exit {code})")
    if output.strip():
        console_block("\n".join(output.strip().splitlines()[-8:]))
    raise typer.Exit(1)
