"""`navig vault devices | grant | revoke | join | leave | sync` — vault federation.

On the AUTHORITY (the install with ``vault.authority.enabled``): enroll devices,
grant each one exactly the secrets it needs, revoke. These verbs act on this
machine's own vault directly — they are never reachable over the network.

On a DEVICE: ``join`` an authority with a one-time code, ``sync`` the offline
cache, ``leave``. Reading goes through ``navig vault get/run vault://…``, which
asks the authority only for labels this machine does not hold itself.

Engine: ``navig_vault.federation`` (authority.py, client.py, protocol.py).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

import typer

from navig_vault._compat import lazy_import

_ch = lazy_import("navig.console_helper")

devices_app = typer.Typer(
    name="devices",
    help="Machines enrolled with this vault authority: enroll, list, revoke",
    no_args_is_help=True,
)

_DURATION = re.compile(r"^\s*(\d+)\s*([smhdw]?)\s*$")
_UNIT = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def _seconds(text: str | None) -> int | None:
    if not text:
        return None
    m = _DURATION.match(text.lower())
    if not m:
        _ch.error(f"Not a duration: {text!r} (use e.g. 90s, 15m, 12h, 30d, 2w)")
        raise typer.Exit(2)
    return int(m.group(1)) * _UNIT[m.group(2)]


def _when(ts: float | None) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _authority():
    from navig_vault.federation.authority import Authority  # noqa: PLC0415

    from navig.vault.core import get_vault  # noqa: PLC0415

    return Authority(get_vault())


def _authority_enabled() -> bool:
    from navig_vault.commands.vault_keys import _authority_status  # noqa: PLC0415

    return _authority_status().get("role") == "authority"


def _device_or_exit(auth, ref: str) -> dict:
    device = auth.find_device(ref)
    if device is None:
        _ch.error(f"No device matches {ref!r}.", "List them: navig vault devices list")
        raise typer.Exit(1)
    return device


# ── authority side ─────────────────────────────────────────────────────────


@devices_app.command("enroll")
def devices_enroll(
    name: str = typer.Argument(..., help="A name for the machine (e.g. neuron-pc, cybesis-vps)"),
    kind: str = typer.Option("client", "--kind", help="client · server · mini"),
    expires: str = typer.Option("", "--expires", help="Device credential lifetime (e.g. 90d); default: until revoked"),
    url: str = typer.Option("", "--url", help="How the device reaches this authority (shown in the join command)"),
):
    """Mint a one-time code (10 min) the new machine redeems with `navig vault join`."""
    auth = _authority()
    try:
        code = auth.create_enrollment(name, kind=kind, device_ttl_s=_seconds(expires))
    except ValueError as exc:
        _ch.error(str(exc))
        raise typer.Exit(2) from None
    target = url or "<authority-url>"
    _ch.success(f"Enrollment code for [bold]{name}[/bold] ({kind}) — single use, valid 10 minutes:")
    _ch.console.print(f"\n    [bold cyan]{code}[/bold cyan]\n")
    _ch.console.print(f"On {name}:  [bold]navig vault join {target}[/bold]   (paste the code when asked)")
    _ch.dim(
        "  Enrollment needs a DIRECT path (loopback, LAN or an SSH forward such as "
        "`ssh -L 8790:127.0.0.1:8790 outpost`) — a relayed request is refused."
    )
    if not _authority_enabled():
        _ch.warning("This install is not serving yet: navig config set vault.authority.enabled true")
    _ch.info(f"Then grant it something: navig vault grant {name} 'vault://hosts/<host>/ssh'")


@devices_app.command("list")
def devices_list(as_json: bool = typer.Option(False, "--json", help="Machine-readable output")):
    """Every enrolled machine, its state and its grants."""
    from navig.console_helper import Table  # noqa: PLC0415

    devices = _authority().list_devices()
    if as_json:
        print(json.dumps(devices, indent=2, default=str))  # noqa: T201
        return
    if not devices:
        _ch.info("No devices enrolled. Next step: navig vault devices enroll <name>")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    for col, wrap in (("Device", False), ("Kind", False), ("State", False), ("Last seen", False),
                      ("Grants", True), ("Next step", False)):
        table.add_column(col, no_wrap=not wrap)
    for d in devices:
        state = {"active": "[green]● active[/green]", "revoked": "[red]✗ revoked[/red]",
                 "expired": "[yellow]○ expired[/yellow]", "pending": "[yellow]○ pending[/yellow]"}[d["state"]]
        grants = ", ".join(
            g["pattern"] + (f" (cache {g['cache_ttl_s']}s)" if g["cache_ttl_s"] else "")
            for g in d["grants"]
        ) or "[dim]none — denied everything[/dim]"
        if d["state"] == "pending":
            nxt = f"on {d['name']}: navig vault join <url>"
        elif d["state"] != "active":
            nxt = "—"
        elif not d["grants"]:
            nxt = f"navig vault grant {d['name']} <pattern>"
        else:
            nxt = f"navig vault devices revoke {d['name']}"
        table.add_row(f"{d['name']} [dim]{d['id'][:8]}[/dim]", d["kind"], state, _when(d["last_seen"]), grants, nxt)
    _ch.console.print(table)


@devices_app.command("revoke")
def devices_revoke(device: str = typer.Argument(..., help="Device name or id")):
    """Revoke a machine now: its next request is refused and its key is destroyed."""
    auth = _authority()
    d = _device_or_exit(auth, device)
    if not auth.revoke_device(d["id"]):
        _ch.info(f"{d['name']} was already revoked.")
        return
    _ch.success(f"Revoked {d['name']}. Its next request is refused and wipes its cache.")
    _ch.dim("  A machine that stays OFFLINE keeps cached values until their TTL ends — rotate those secrets if it was compromised.")


def vault_grant(
    device: str = typer.Argument(..., help="Device name or id"),
    pattern: str = typer.Argument(..., help="What it may read: vault://hosts/<h>/ssh, host/<h>/*, …"),
    cache_ttl: str = typer.Option("0", "--cache-ttl", help="Allow an offline copy for this long (e.g. 12h); 0 = never"),
    expires: str = typer.Option("", "--expires", help="Grant lifetime (e.g. 30d); default: until revoked"),
    allow_list: bool = typer.Option(False, "--list", help="Also let it list matching labels"),
):
    """Let one device read the secrets matching PATTERN (default: denied everything)."""
    auth = _authority()
    d = _device_or_exit(auth, device)
    actions = ("read", "list") if allow_list else ("read",)
    try:
        auth.grant(d["id"], pattern, cache_ttl_s=_seconds(cache_ttl) or 0,
                   expires_in_s=_seconds(expires), actions=actions)
    except ValueError as exc:
        _ch.error(str(exc))
        raise typer.Exit(2) from None
    _ch.success(f"{d['name']} may now read {pattern}")


def vault_revoke(
    device: str = typer.Argument(..., help="Device name or id"),
    pattern: str = typer.Argument(None, help="One grant to remove; omit to remove ALL its grants"),
):
    """Remove grants from a device (the device stays enrolled; see `devices revoke`)."""
    auth = _authority()
    d = _device_or_exit(auth, device)
    try:
        n = auth.revoke_grants(d["id"], pattern)
    except ValueError as exc:
        _ch.error(str(exc))
        raise typer.Exit(2) from None
    if not n:
        _ch.warning(f"{d['name']} had no matching grant.")
        raise typer.Exit(1)
    _ch.success(f"Removed {n} grant(s) from {d['name']}.")


# ── device side ─────────────────────────────────────────────────────────────


def vault_join(
    url: str = typer.Argument(..., help="The authority's gateway URL, e.g. http://127.0.0.1:8790 over an SSH forward"),
    code: str = typer.Option("", "--code", help="Enrollment code (prompted when omitted)"),
):
    """Enroll THIS machine with a vault authority using a one-time code."""
    from navig_vault.federation.client import FederationError  # noqa: PLC0415

    from navig_vault.commands.vault_keys import _read_secret_input  # noqa: PLC0415
    from navig.vault.federation_client import client  # noqa: PLC0415

    code = code or _read_secret_input("Enrollment code")
    try:
        info = client().join(url, code)
    except FederationError as exc:
        _ch.error(str(exc))
        raise typer.Exit(1) from None
    _ch.success(f"Enrolled as {info['name']} ({info['kind']}) with {info['url']}")
    _ch.info("Next step: navig vault sync --status   (the authority decides what this machine may read)")


def vault_leave():
    """Forget this machine's authority credentials and wipe its offline cache."""
    from navig.vault.federation_client import client  # noqa: PLC0415

    fed = client()
    if not fed.enrolled():
        _ch.info("This machine is not enrolled with a vault authority.")
        return
    n = fed.leave()
    _ch.success(f"Left the authority; {n} cached value(s) wiped. (Revoke it there too: navig vault devices revoke)")


def vault_sync(status: bool = typer.Option(False, "--status", help="Only show what is cached and what is granted")):
    """Refresh the offline cache: drop expired and no-longer-granted values."""
    from navig_vault.federation.client import FederationError  # noqa: PLC0415

    from navig.console_helper import Table  # noqa: PLC0415
    from navig.vault.federation_client import client  # noqa: PLC0415

    fed = client()
    if not fed.enrolled():
        _ch.info("Not enrolled with a vault authority — secrets stay on this machine. (navig vault join <url>)")
        return
    if not status:
        try:
            result = fed.sync()
        except FederationError as exc:
            _ch.error(str(exc))
            raise typer.Exit(1) from None
        _ch.success(
            f"Cache synced: {len(result['kept'])} kept, {len(result['dropped'])} dropped, "
            f"{len(result['expired'])} expired."
        )
    creds = fed.credentials() or {}
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Cached secret", no_wrap=False)
    table.add_column("Version", no_wrap=True)
    table.add_column("Usable offline until", no_wrap=True)
    for e in fed.cache_entries():
        until = "[red]expired[/red]" if e["expired"] else _when(e["expires_at"])
        table.add_row(e["label"], str(e["version"]), until)
    _ch.console.print(f"[dim]Authority:[/dim] {creds.get('url', '?')}  [dim]device:[/dim] {creds.get('name', '?')}")
    if table.row_count:
        _ch.console.print(table)
    else:
        _ch.dim("  Nothing cached — every read asks the authority (cache is off unless a grant sets --cache-ttl).")
    try:
        info = fed.status()
        patterns = ", ".join(g["pattern"] for g in info.get("grants", [])) or "none"
        _ch.console.print(f"[green]● authority reachable[/green]  [dim]grants:[/dim] {patterns}")
    except FederationError as exc:
        _ch.warning(f"Authority not reachable or refused: {exc}")


def register(app: typer.Typer) -> None:
    app.add_typer(devices_app, name="devices")
    app.command("grant")(vault_grant)
    app.command("revoke")(vault_revoke)
    app.command("join")(vault_join)
    app.command("leave")(vault_leave)
    app.command("sync")(vault_sync)
