"""``navig router`` — the operator's view of the native LLM router.

House style: Rich tables with semantic glyphs, a closing next-step nudge, and
``--json`` on everything a script might parse. This module never prints a key:
provider rows say present/missing, and a minted local token is shown once, by
design, at the moment it is created.
"""

from __future__ import annotations

from typing import Annotated, Any

import typer
from navig import console_helper as ch
from rich.table import Table

from .. import service
from ..config import ConfigError
from ..types import RouterError

CMD = "navig router"

router_app = typer.Typer(
    name="router",
    help="🧭 Native LLM router: aliases, fallbacks, retries, cost — one OpenAI/Anthropic endpoint.",
    no_args_is_help=True,
)
keys_app = typer.Typer(
    name="keys",
    help="Which provider keys the router can see (never the values), and the router's own token.",
    no_args_is_help=True,
)
router_app.add_typer(keys_app, name="keys")

_KEY_GLYPH = {
    "present": "[green]● present[/green]",
    "missing": "[red]✗ missing[/red]",
    "unavailable": "[yellow]? unavailable[/yellow]",
    "ambiguous": "[yellow]? ambiguous[/yellow]",
    "invalid": "[yellow]? invalid[/yellow]",
    "none": "[dim]○ not required[/dim]",
}
_STATUS_GLYPH = {
    "ok": "[green]● ok[/green]",
    "error": "[red]✗ error[/red]",
}


# ── shared helpers ──────────────────────────────────────────────────────────


def _fail(exc: Exception, *, as_json: bool) -> None:
    code = getattr(exc, "code", "error")
    message = str(exc)
    if as_json:
        ch.emit_json({"ok": False, "error": {"code": code, "message": message}})
    else:
        ch.error("The router could not answer.", message)
        ch.console.print(f"  [dim]Next[/dim] [cyan]{CMD} status[/cyan]")
    raise typer.Exit(1)


def _emit(data: Any, as_json: bool) -> bool:
    if as_json:
        ch.emit_json(data)
        return True
    return False


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _money(value: Any) -> str:
    return f"${_num(value):.4f}" if _num(value) else "[dim]$0[/dim]"


def _ms(value: Any) -> str:
    if not value:
        return "[dim]—[/dim]"
    return f"{int(_num(value))} ms"


def _latency(row: dict[str, Any]) -> dict[str, Any]:
    latency = row.get("latency")
    return latency if isinstance(latency, dict) else {}


# ── status ──────────────────────────────────────────────────────────────────

@router_app.command("status")
def router_status(
    as_json: Annotated[bool, typer.Option("--json", help="Emit the snapshot as JSON.")] = False,
) -> None:
    """The router at a glance: config, module, keys, aliases and spend."""
    try:
        snapshot = service.status_snapshot()
    except (ConfigError, RouterError) as exc:
        _fail(exc, as_json=as_json)
        return
    if _emit(snapshot, as_json):
        return

    ch.header("LLM Router")
    module = {True: "[green]● enabled[/green]", False: "[dim]○ disabled[/dim]"}.get(
        snapshot["module_enabled"], "[yellow]? unknown[/yellow]")
    ch.console.print(f"  [dim]module[/dim] {module}"
                     f"   [dim]config[/dim] [cyan]{snapshot['config']}[/cyan]")
    ch.console.print(
        f"  [dim]strategy[/dim] [bold]{snapshot['settings']['strategy']}[/bold]"
        f"   [dim]retries[/dim] {snapshot['settings']['retries']}"
        f"   [dim]auth[/dim] {'on' if snapshot['settings']['auth_enabled'] else 'off'}"
        f"   [dim]source[/dim] {snapshot['config_source']}"
    )

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Provider", style="bold", no_wrap=True)
    table.add_column("Key", no_wrap=True)
    table.add_column("Models", no_wrap=True, justify="right")
    table.add_column("Requests", no_wrap=True, justify="right")
    table.add_column("p50", no_wrap=True, justify="right")
    table.add_column("Next step", no_wrap=True)
    for provider_id, row in snapshot["providers"].items():
        key = _KEY_GLYPH.get(str(row.get("key")), "[dim]—[/dim]")
        latency = _latency(row).get("p50_ms")
        next_step = (
            f"[dim]{CMD} keys status[/dim]" if row.get("key") == "missing"
            else f"[dim]{CMD} aliases[/dim]"
        )
        table.add_row(
            provider_id + ("" if row.get("enabled", True) else " [dim](off)[/dim]"),
            key,
            str(row.get("models", 0)),
            str(row.get("requests", 0)),
            _ms(latency),
            next_step,
        )
    ch.console.print(table)

    totals = snapshot["totals"]
    ch.console.print(
        f"  [dim]requests[/dim] {totals.get('requests', 0)}"
        f"   [dim]errors[/dim] {totals.get('errors', 0)}"
        f"   [dim]tokens[/dim] "
        f"{totals.get('prompt_tokens', 0) + totals.get('completion_tokens', 0):,}"
        f"   [dim]spend[/dim] {_money(totals.get('cost_usd'))}"
        f"   [dim]aliases[/dim] {len(snapshot['aliases'])}"
    )
    ch.console.print(
        f"\n  [dim]Next[/dim] [cyan]{CMD} test navig/fast[/cyan] checks a live call"
        f" · [cyan]{CMD} keys status[/cyan] shows what is missing"
    )


# ── providers ───────────────────────────────────────────────────────────────

@router_app.command("providers")
def router_providers(
    as_json: Annotated[bool, typer.Option("--json", help="Emit providers as JSON.")] = False,
) -> None:
    """Every configured upstream: API shape, key presence, models and traffic."""
    try:
        snapshot = service.status_snapshot()
    except (ConfigError, RouterError) as exc:
        _fail(exc, as_json=as_json)
        return
    if _emit(snapshot["providers"], as_json):
        return

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Provider", style="bold", no_wrap=True)
    table.add_column("API", no_wrap=True)
    table.add_column("Key", no_wrap=True)
    table.add_column("Models", no_wrap=True, justify="right")
    table.add_column("Req", no_wrap=True, justify="right")
    table.add_column("Err", no_wrap=True, justify="right")
    table.add_column("p50", no_wrap=True, justify="right")
    table.add_column("Base URL", overflow="fold")
    for provider_id, row in snapshot["providers"].items():
        table.add_row(
            provider_id,
            row.get("api", "openai"),
            _KEY_GLYPH.get(str(row.get("key")), "[dim]—[/dim]"),
            str(row.get("models", 0)),
            str(row.get("requests", 0)),
            str(row.get("errors", 0)),
            _ms(_latency(row).get("p50_ms")),
            row.get("base_url", ""),
        )
    ch.console.print(table)
    missing = [pid for pid, row in snapshot["providers"].items() if row.get("key") == "missing"]
    if missing:
        ch.console.print(
            f"\n  [dim]Next[/dim] add {', '.join(missing)} in the vault, then"
            f" [cyan]{CMD} keys status[/cyan]")


# ── aliases ─────────────────────────────────────────────────────────────────

@router_app.command("aliases")
def router_aliases(
    as_json: Annotated[bool, typer.Option("--json", help="Emit aliases as JSON.")] = False,
) -> None:
    """The names clients ask for, and the chain behind each of them."""
    try:
        snapshot = service.status_snapshot()
    except (ConfigError, RouterError) as exc:
        _fail(exc, as_json=as_json)
        return
    if _emit(snapshot["aliases"], as_json):
        return

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Alias", style="bold", no_wrap=True)
    table.add_column("Strategy", no_wrap=True)
    table.add_column("Primary", no_wrap=True)
    table.add_column("Fallbacks", overflow="fold")
    table.add_column("Req", no_wrap=True, justify="right")
    table.add_column("Spend", no_wrap=True, justify="right")
    for name, row in snapshot["aliases"].items():
        fallbacks = ", ".join(row.get("targets", [])[1:]) or "[dim]—[/dim]"
        table.add_row(
            name,
            row.get("strategy", "priority"),
            row.get("primary", ""),
            fallbacks,
            str(row.get("requests", 0)),
            _money(row.get("cost_usd")),
        )
    ch.console.print(table)
    ch.console.print(
        f"\n  [dim]Next[/dim] [cyan]{CMD} test <alias>[/cyan] proves a chain;"
        f" a request can override with [dim]x-router-strategy[/dim]"
    )


# ── models ──────────────────────────────────────────────────────────────────

@router_app.command("models")
def router_models(
    include_providers: Annotated[bool, typer.Option(
        "--include-providers", help="Also list each provider's direct model ids."
    )] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the registry as JSON.")] = False,
) -> None:
    """What ``GET /v1/models`` answers, without starting the daemon."""
    try:
        router = service.get_router()
        entries = router.model_entries(include_providers=include_providers)
    except (ConfigError, RouterError) as exc:
        _fail(exc, as_json=as_json)
        return
    if _emit(entries, as_json):
        return

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Model", style="bold", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Primary", no_wrap=True)
    table.add_column("Detail", overflow="fold")
    for entry in entries:
        router_meta = entry.get("router") or {}
        kind = "alias" if entry.get("owned_by") == "navig-router" else "provider"
        table.add_row(
            entry["id"],
            kind,
            router_meta.get("primary", ""),
            router_meta.get("description") or ", ".join(router_meta.get("targets", [])),
        )
    ch.console.print(table)
    ch.console.print(
        "\n  [dim]Next[/dim] point a client at [cyan]/v1/models[/cyan]"
        " · add [dim]--include-providers[/dim] to see raw model ids")


# ── test ────────────────────────────────────────────────────────────────────

@router_app.command("test")
def router_test(
    alias: Annotated[str, typer.Argument(help="An alias (navig/fast) or provider/model.")],
    prompt: Annotated[str, typer.Option("--prompt", "-p", help="The tiny prompt to send.")] = (
        "Reply with the single word: ok"
    ),
    strategy: Annotated[str, typer.Option(
        "--strategy", help="priority · cheapest · lowest-latency · round-robin")] = "",
    no_fallback: Annotated[bool, typer.Option(
        "--no-fallback", help="Try only the primary target.")] = False,
    dry_run: Annotated[bool, typer.Option(
        "--dry-run", help="Resolve and print the chain without calling a provider.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the result as JSON.")] = False,
) -> None:
    """Resolve an alias (or send one tiny live prompt through it)."""
    body = {"model": alias, "messages": [{"role": "user", "content": prompt}]}
    try:
        router = service.get_router()
        if dry_run:
            plan = router.plan(
                alias, strategy=strategy or None, allow_fallback=not no_fallback, body=body)
            data = {"dry_run": True, **plan.to_dict()}
            if _emit(data, as_json):
                return
            ch.success(f"{alias} resolves to {len(plan.targets)} target(s), "
                       f"strategy [bold]{plan.strategy}[/bold]")
            table = Table(box=None, show_header=True, padding=(0, 2))
            table.add_column("#", no_wrap=True, justify="right")
            table.add_column("Target", style="bold", no_wrap=True)
            table.add_column("Role", no_wrap=True)
            for index, target in enumerate(plan.targets, start=1):
                table.add_row(str(index), target.label, "primary" if index == 1 else "fallback")
            ch.console.print(table)
            return

        result = service.test_alias(
            router, alias, prompt,
            strategy=strategy or None,
            allow_fallback=not no_fallback,
        )
    except (ConfigError, RouterError) as exc:
        _fail(exc, as_json=as_json)
        return

    if _emit(result, as_json):
        return
    ch.success(f"{alias} → {result['target']}  [dim]({result['latency_ms']} ms, "
               f"{result['strategy']})[/dim]")
    ch.console.print(f"  [dim]reply[/dim] {result['reply'] or '[dim](empty)[/dim]'}")
    usage = result["usage"]
    ch.console.print(
        f"  [dim]tokens[/dim] {usage['prompt_tokens']} in · {usage['completion_tokens']} out"
        f"   [dim]cost[/dim] {_money(usage['cost_usd'])}"
        + ("  [yellow](estimated)[/yellow]" if usage.get("estimated") else "")
    )
    if len(result.get("attempts", [])) > 1:
        ch.console.print(f"  [dim]attempts[/dim] {len(result['attempts'])} "
                         f"(failover or retry — see [cyan]{CMD} log[/cyan])")


# ── log ─────────────────────────────────────────────────────────────────────

@router_app.command("log")
def router_log(
    limit: Annotated[int, typer.Option("--limit", "-n", help="Most recent rows.")] = 20,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the rows as JSON.")] = False,
) -> None:
    """The redacted request log: no prompt, no completion, no key."""
    try:
        router = service.get_router()
        rows = router.stats.recent(max(1, limit))
    except (ConfigError, RouterError) as exc:
        _fail(exc, as_json=as_json)
        return
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("No requests recorded yet.")
        ch.console.print(f"  [dim]Next[/dim] [cyan]{CMD} test navig/fast[/cyan]")
        return

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Time", no_wrap=True)
    table.add_column("Alias", no_wrap=True)
    table.add_column("Target", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Latency", no_wrap=True, justify="right")
    table.add_column("Tokens", no_wrap=True, justify="right")
    table.add_column("Cost", no_wrap=True, justify="right")
    table.add_column("Error", overflow="fold")
    for row in rows:
        error = row.get("error") or {}
        message = error.get("code") or error.get("message") if isinstance(error, dict) else ""
        table.add_row(
            str(row.get("ts", ""))[11:19] or "—",
            str(row.get("alias") or row.get("requested_model") or "—"),
            f"{row.get('provider', '—')}/{row.get('model', '—')}",
            _STATUS_GLYPH.get(str(row.get("status")), "[dim]—[/dim]"),
            _ms(row.get("latency_ms")),
            str(int(row.get("total_tokens")
                    or (row.get("prompt_tokens") or 0) + (row.get("completion_tokens") or 0))),
            _money(row.get("cost_usd")),
            str(message or ""),
        )
    ch.console.print(table)
    ch.console.print(f"\n  [dim]Next[/dim] [cyan]{CMD} stats[/cyan] aggregates the same data")


# ── stats ───────────────────────────────────────────────────────────────────

@router_app.command("stats")
def router_stats(
    as_json: Annotated[bool, typer.Option("--json", help="Emit aggregates as JSON.")] = False,
) -> None:
    """Requests, errors, latency and spend per provider, model and alias."""
    try:
        summary = service.get_router().stats.summary()
    except (ConfigError, RouterError) as exc:
        _fail(exc, as_json=as_json)
        return
    if _emit(summary, as_json):
        return

    totals = summary["totals"]
    ch.header("LLM Router — stats")
    ch.console.print(
        f"  [dim]requests[/dim] {totals.get('requests', 0)}"
        f"   [dim]errors[/dim] {totals.get('errors', 0)}"
        f"   [dim]in[/dim] {totals.get('prompt_tokens', 0):,}"
        f"   [dim]out[/dim] {totals.get('completion_tokens', 0):,}"
        f"   [dim]spend[/dim] {_money(totals.get('cost_usd'))}"
    )
    for label, singular, key in (
        ("Providers", "Provider", "providers"),
        ("Aliases", "Alias", "aliases"),
    ):
        rows = summary.get(key) or {}
        if not rows:
            continue
        ch.console.print(f"\n  [bold]{label}[/bold]")
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column(singular, style="bold", no_wrap=True)
        table.add_column("Req", no_wrap=True, justify="right")
        table.add_column("Err", no_wrap=True, justify="right")
        table.add_column("p50", no_wrap=True, justify="right")
        table.add_column("p95", no_wrap=True, justify="right")
        table.add_column("Tokens", no_wrap=True, justify="right")
        table.add_column("Spend", no_wrap=True, justify="right")
        for name, row in rows.items():
            latency = row.get("latency") or {}
            table.add_row(
                name,
                str(row.get("requests", 0)),
                str(row.get("errors", 0)),
                _ms(latency.get("p50_ms")),
                _ms(latency.get("p95_ms")),
                str(int(row.get("prompt_tokens", 0)) + int(row.get("completion_tokens", 0))),
                _money(row.get("cost_usd")),
            )
        ch.console.print(table)
    ch.console.print(f"\n  [dim]Next[/dim] [cyan]{CMD} log[/cyan] shows the individual requests")


# ── keys ────────────────────────────────────────────────────────────────────

@keys_app.command("status")
def router_keys_status(
    as_json: Annotated[bool, typer.Option("--json", help="Emit presence, never values.")] = False,
) -> None:
    """Which provider keys resolve (present/missing), and the router's own token."""
    try:
        router = service.get_router()
        rows = service.provider_keys(router)
        auth = service.auth_snapshot(router)
    except (ConfigError, RouterError) as exc:
        _fail(exc, as_json=as_json)
        return

    payload = {"providers": rows, "auth": auth}
    if _emit(payload, as_json):
        return

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Provider", style="bold", no_wrap=True)
    table.add_column("Reference", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Required", no_wrap=True)
    table.add_column("Next step", no_wrap=True)
    for row in rows:
        status = _KEY_GLYPH.get(str(row["status"]), "[dim]—[/dim]")
        next_step = (
            f"[dim]{CMD} test[/dim]" if row["present"]
            else f"[dim]store vault:{row['provider']}[/dim]"
        )
        table.add_row(
            row["provider"],
            str(row.get("reference") or "—"),
            status,
            "yes" if row["required"] else "no",
            next_step,
        )
    ch.console.print(table)

    ch.console.print(
        f"\n  [dim]auth[/dim] {'on' if auth['enabled'] else 'off (open)'}"
        f"   [dim]local tokens[/dim] {auth['local_tokens']}"
        f"   [dim]vault token[/dim] {auth['vault_token']}"
        f"   [dim]ref[/dim] vault:{auth['vault_ref']}"
    )
    if auth["enabled"] and not auth["local_tokens"] and auth["vault_token"] == "missing":
        ch.warning("No router token yet — /v1 requests will answer 401.",
                   f"Mint one with `{CMD} keys init` (shown once).")
    elif auth["enabled"]:
        ch.console.print(f"  [dim]Next[/dim] [cyan]{CMD} keys init --label claude-code[/cyan] "
                         f"mints another client token")


@keys_app.command("init")
def router_keys_init(
    label: Annotated[str, typer.Option("--label", "-l", help="Which client this token is for.")] = (
        "local"
    ),
    rotate: Annotated[bool, typer.Option(
        "--rotate", help="Replace an existing token with the same label.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the token as JSON.")] = False,
) -> None:
    """Mint a local router token — it is shown exactly once."""
    try:
        router = service.get_router()
        auth = service.get_auth(router)
        token, record = auth.create_token(label, replace=rotate)
    except (ConfigError, RouterError) as exc:
        _fail(exc, as_json=as_json)
        return
    if as_json:
        ch.emit_json({
            "ok": True, "token": token, "id": record["id"],
            "label": record["label"], "created_at": record["created_at"],
        })
        return
    ch.success(f"Token minted for {record['label']}  [dim](id {record['id']})[/dim]")
    ch.panel(
        f"[bold]{token}[/bold]",
        title="Copy it now — the router stores only a hash",
        style="green",
    )
    ch.console.print(
        "  [dim]Claude Code[/dim]  export ANTHROPIC_AUTH_TOKEN=<token>"
        "\n  [dim]OpenAI-style[/dim] Authorization: Bearer <token>"
        f"\n\n  [dim]Next[/dim] [cyan]{CMD} keys status[/cyan]"
    )


@keys_app.command("revoke")
def router_keys_revoke(
    target: Annotated[str, typer.Argument(help="Token label, id or id prefix.")],
    as_json: Annotated[bool, typer.Option("--json", help="Emit the result as JSON.")] = False,
) -> None:
    """Revoke a local router token."""
    try:
        auth = service.get_auth(service.get_router())
        removed = auth.revoke_token(target)
    except (ConfigError, RouterError) as exc:
        _fail(exc, as_json=as_json)
        return
    if _emit({"ok": removed, "revoked": target}, as_json):
        return
    if removed:
        ch.success(f"Revoked {target}.")
    else:
        ch.error(f"No local token matches {target}.")
        raise typer.Exit(1)
