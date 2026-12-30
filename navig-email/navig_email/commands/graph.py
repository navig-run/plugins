"""``navig email graph`` — connect an Outlook / Microsoft 365 mailbox over Graph.

One Entra app registration, then a device-code sign-in. No client secret is stored: a
public client is the only shape a local-first app should use. The refresh token goes to
the encrypted vault; the app reads with delegated ``Mail.Read``.

Read ``navig_email.graph_auth`` for the registration steps the ``setup`` command prints.
"""

from __future__ import annotations

import json as _json
from typing import Annotated, Any

import typer

from navig_sdk import console as ch
from navig_sdk.host import command_name

CMD = command_name("email")

graph_app = typer.Typer(
    help="📬 Microsoft Graph (Outlook / Microsoft 365): device-code connect, status, disconnect.",
    no_args_is_help=True,
)

_SETUP_STEPS = """\
1. Open https://entra.microsoft.com → Applications → App registrations → New registration.
2. Supported account types: "Accounts in any organizational directory and personal
   Microsoft accounts" (use your tenant's single-tenant option only if you want to).
3. Authentication → "Allow public client flows" → Yes. (No client secret, no redirect URI.)
4. API permissions → Microsoft Graph → Delegated permissions → Mail.Read → Grant consent
   (tenant admins may need to approve).
5. Copy the Application (client) ID and paste it here:

   navig email graph setup --client-id <application-id> [--tenant <tenant-id-or-domain>]

Then:  navig email graph connect   → open the printed URL, enter the printed code."""


def _print_json(payload: Any) -> None:
    ch.console.print_json(_json.dumps(payload, default=str))


def _masked(value: str) -> str:
    return f"{value[:8]}…" if len(value) > 8 else value


@graph_app.command("setup")
def cmd_setup(
    client_id: Annotated[str | None, typer.Option("--client-id", help="Application (client) ID from Entra.")] = None,
    tenant: Annotated[str, typer.Option("--tenant", help="common, a tenant id, or a domain.")] = "common",
) -> None:
    """How to register the Entra app, and save its client id when given."""
    ch.panel(_SETUP_STEPS, title="Microsoft Graph — one-time app registration")
    if client_id:
        from navig_email import graph_auth

        graph_auth.save_client(client_id, tenant)
        ch.success("Client id saved", f"tenant {tenant} · next: {CMD} graph connect")


@graph_app.command("connect")
def cmd_connect(
    client_id: Annotated[str | None, typer.Option("--client-id", help="Overrides the saved application id.")] = None,
    tenant: Annotated[str, typer.Option("--tenant", help="common, a tenant id, or a domain.")] = "common",
    wait: Annotated[int, typer.Option("--wait", help="Seconds to allow for approval.")] = 300,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Sign in with a device code and store the refresh token in the vault."""
    from navig_email import graph_auth

    client = graph_auth.client_id(client_id or "")
    if not client:
        ch.error("No Microsoft client id", f"Run `{CMD} graph setup` first (prints the 5 steps).")
        raise typer.Exit(1)
    if client_id:
        graph_auth.save_client(client_id, tenant)
    try:
        flow = graph_auth.start_device_flow(client, tenant_value=tenant)
    except graph_auth.GraphAuthError as exc:
        ch.error("Could not start the device-code flow", str(exc))
        raise typer.Exit(1) from exc
    if as_json:
        _print_json({"user_code": flow.get("user_code"), "verification_uri": flow.get("verification_uri")})
    else:
        ch.info("Open this URL and enter the code", str(flow.get("verification_uri")))
        ch.success(f"Code: {flow.get('user_code')}", "the code expires in a few minutes")
    ch.dim(f"Waiting for approval (up to {wait}s)…")
    try:
        identity = graph_auth.poll_device_flow(
            client,
            str(flow.get("device_code")),
            tenant_value=tenant,
            interval=int(flow.get("interval") or 5),
            expires_in=min(int(flow.get("expires_in") or 900), wait),
        )
    except graph_auth.GraphAuthError as exc:
        ch.error("Microsoft sign-in did not complete", str(exc))
        raise typer.Exit(1) from exc
    if as_json:
        _print_json(identity)
        return
    ch.success(f"Microsoft Graph connected: {identity.get('account') or 'unknown account'}",
               f"tenant {identity.get('tenant')} · Mail.Read")
    ch.dim(f"Next: {CMD} status · {CMD} list -n 5")


@graph_app.command("status")
def cmd_status(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Whether a Graph account is connected, and with which app/tenant."""
    from navig_email import graph_auth

    stored = graph_auth.load()
    payload = {
        "connected": bool(stored.get("refresh_token")),
        "account": stored.get("account", ""),
        "tenant": stored.get("tenant", ""),
        "client_id": _masked(stored.get("client_id", "")),
        "client_configured": bool(graph_auth.client_id()),
    }
    if as_json:
        _print_json(payload)
        return
    if not payload["connected"]:
        ch.warning("No Microsoft Graph account connected", f"Run: {CMD} graph setup")
        raise typer.Exit(1)
    ch.success(f"Graph: {payload['account']}", f"tenant {payload['tenant']} · app {payload['client_id']}")


@graph_app.command("disconnect")
def cmd_disconnect() -> None:
    """Forget the stored Graph refresh token (the Entra app registration stays)."""
    from navig_email import graph_auth

    if graph_auth.remove():
        ch.success("Microsoft Graph disconnected", "the refresh token was removed from the vault")
    else:
        ch.warning("Nothing to disconnect")


__all__ = ["graph_app"]
