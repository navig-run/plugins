"""`navig vault status | run | rotate | backup | restore | recovery …` — key custody verbs.

Registered onto ``vault_app`` by ``commands/vault.py`` (same pattern as
``vault_svg``). The engine lives in ``navig_vault`` (keyslots, backup, refs);
this module is presentation + exit codes only.

Nothing here prints a secret value except the recovery key, exactly once, when
it is created — that is the only moment it exists in plaintext.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import typer

from navig_vault._compat import lazy_import

_ch = lazy_import("navig.console_helper")

recovery_app = typer.Typer(
    name="recovery",
    help="The offline recovery key: create it once, prove you still have it",
    no_args_is_help=True,
)


def _vault():
    from navig.vault.core import get_vault  # noqa: PLC0415

    return get_vault()


def _read_secret_input(prompt: str) -> str:
    """One secret line from a hidden prompt (TTY) or stdin (pipe) — never from argv.

    A hidden prompt on a piped stdin blocks forever on Windows (msvcrt), so the
    pipe is read directly instead.
    """
    if sys.stdin is not None and sys.stdin.isatty():
        return typer.prompt(prompt, hide_input=True).strip()
    line = sys.stdin.readline() if sys.stdin is not None else ""
    return line.rstrip("\r\n").strip()


# ── status ──────────────────────────────────────────────────────────────────


def _status_data(vault) -> dict:
    slots = vault.keyring.slots()
    kinds = sorted({s.kind for s in slots})
    last = None
    try:
        with vault._store._lock:
            row = vault._store._connect().execute(
                "SELECT ts, action, actor FROM vault_audit ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if row:
            last = {"ts": row["ts"], "action": row["action"], "actor": row["actor"]}
    except Exception:  # noqa: BLE001 — status must render even on an odd store
        last = None
    authority = _authority_status()
    try:
        unreadable = vault.unreadable_items()
    except Exception:  # noqa: BLE001 — a locked vault: unknown, not "none"
        unreadable = None
    return {
        "unreadable": unreadable,
        "vault_dir": str(vault.vault_dir),
        "mode": "legacy" if vault.is_legacy() else "keyslots",
        "keyslots": kinds,
        "items": vault._store.count(),
        "recovery": "recovery" in kinds,
        "device_slot": next((k for k in ("dpapi", "keyfile") if k in kinds), None),
        "last_audit": last,
        "authority": authority,
    }


def _authority_status() -> dict:
    """This install's federation role, read from config (fresh manager, no singleton)."""
    try:
        from navig.config import ConfigManager  # noqa: PLC0415
        from navig.core.coerce import coerce_bool  # noqa: PLC0415

        cm = ConfigManager()
        enabled = coerce_bool(cm.get("vault.authority.enabled"), default=False)
        url = cm.get("vault.authority.url") or ""
        intended = str(cm.get("vault.role") or "")  # set once by the install profile
    except Exception:  # noqa: BLE001
        return {"role": "unknown"}
    if enabled:
        return {"role": "authority"}
    try:
        from navig.vault.federation_client import client  # noqa: PLC0415

        creds = client().credentials()
    except Exception:  # noqa: BLE001 — status renders without it
        creds = None
    if creds:
        return {"role": "client", "url": str(creds.get("url", ""))}
    if url:
        return {"role": "client", "url": str(url)}
    if intended == "client":
        # The profile says this machine reads its secrets from an authority, and it
        # has not joined one yet: say so instead of reporting a plain "local".
        return {"role": "client (not joined)", "url": "navig vault join <authority-url>"}
    return {"role": "local"}


def vault_status(as_json: bool = typer.Option(False, "--json", help="Machine-readable output")):
    """Key custody at a glance: keyslots, recovery, item count, federation role."""
    from navig.console_helper import Table  # noqa: PLC0415

    data = _status_data(_vault())
    if as_json:
        print(json.dumps(data, indent=2))  # noqa: T201 — machine output
        return

    def ok(flag: bool, good: str, bad: str) -> str:
        return f"[green]● {good}[/green]" if flag else f"[yellow]⚠ {bad}[/yellow]"

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Check", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Detail")
    table.add_column("Next step", no_wrap=True)
    legacy = data["mode"] == "legacy"
    table.add_row(
        "Key model",
        ok(not legacy, "keyslots", "legacy"),
        "master key derived from this machine's fingerprint only" if legacy
        else "random master key, wrapped per protector",
        "navig vault recovery init" if legacy else "—",
    )
    device = data["device_slot"]
    table.add_row(
        "Device protection",
        ok(bool(device), device or "", "fingerprint only"),
        {"dpapi": "Windows DPAPI (this user)", "keyfile": "owner-only key file"}.get(device or "", "anyone with this machine's identity + the vault files"),
        "—" if device else "navig vault recovery init",
    )
    table.add_row(
        "Recovery key",
        ok(data["recovery"], "set", "none"),
        "an offline key can restore this vault anywhere" if data["recovery"]
        else "losing this machine loses every secret",
        "navig vault backup" if data["recovery"] else "navig vault recovery init",
    )
    table.add_row("Items", f"[dim]{data['items']}[/dim]", data["vault_dir"], "navig vault list")
    unreadable = data["unreadable"]
    if unreadable is None:
        table.add_row("Unreadable items", "[yellow]⚠ unknown[/yellow]", "the vault is locked", "—")
    elif unreadable:
        table.add_row(
            "Unreadable items", f"[yellow]⚠ {len(unreadable)}[/yellow]",
            f"sealed under an older key, nothing can open them: {', '.join(unreadable)}",
            "navig vault delete <label>",
        )
    role = data["authority"].get("role", "unknown")
    table.add_row(
        "Federation",
        f"[dim]{role}[/dim]",
        data["authority"].get("url", "secrets stay on this machine" if role == "local" else ""),
        "navig vault devices list" if role == "authority" else "—",
    )
    last = data["last_audit"]
    table.add_row(
        "Last activity",
        "[dim]—[/dim]" if not last else f"[dim]{last['action']}[/dim]",
        "" if not last else f"{last['ts']} by {last['actor']}",
        "navig vault audit",
    )
    _ch.console.print(table)
    if legacy or not data["recovery"]:
        _ch.info("Next step: navig vault recovery init — then keep the key offline.")


# ── recovery ────────────────────────────────────────────────────────────────


@recovery_app.command("init")
def recovery_init(
    replace: bool = typer.Option(False, "--replace", help="Replace an existing recovery key (the old one stops working)"),
):
    """Create the offline recovery key (shown once). Migrates a legacy vault first."""
    vault = _vault()
    if vault.is_legacy():
        made = vault.migrate_to_keyslots()
        _ch.success(f"Vault moved to keyslots ({', '.join(made)}); no item was re-encrypted.")
    if vault.keyring.initialized() and any(s.kind == "recovery" for s in vault.keyring.slots()) and not replace:
        _ch.warning("This vault already has a recovery key. Use --replace to issue a new one.")
        raise typer.Exit(1)
    key = vault.add_recovery()
    _ch.console.print()
    _ch.console.print("[bold]Recovery key[/bold] — shown ONCE, stored nowhere on this machine:")
    _ch.console.print(f"\n    [bold cyan]{key}[/bold cyan]\n")
    _ch.console.print(
        "[dim]Write it down or put it in a password manager OFF this machine. With it, "
        "`navig vault restore` rebuilds the vault from a backup on any machine; without it, "
        "a backup cannot be opened.[/dim]"
    )
    _ch.info("Next step: navig vault recovery verify   (then: navig vault backup)")


@recovery_app.command("verify")
def recovery_verify():
    """Prove a recovery key opens this vault (reads it from a hidden prompt or stdin)."""
    vault = _vault()
    if not any(s.kind == "recovery" for s in vault.keyring.slots()):
        _ch.error("This vault has no recovery key.", "Create one: navig vault recovery init")
        raise typer.Exit(1)
    key = _read_secret_input("Recovery key")
    if vault.verify_recovery(key):
        _ch.success("That recovery key opens this vault.")
        return
    _ch.error("That recovery key does NOT open this vault.")
    raise typer.Exit(1)


# ── backup / restore ────────────────────────────────────────────────────────


def vault_backup(
    to: str = typer.Option("", "--to", help="Backup file (default: <vault dir>/../vault-backups/)"),
):
    """Write an encrypted backup only the offline recovery key can open."""
    from navig_vault.backup import BackupError, write_backup  # noqa: PLC0415

    from navig.platform.paths import resolve_user_path  # noqa: PLC0415

    vault = _vault()
    if to:
        path = resolve_user_path(to)
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = Path(vault.vault_dir).parent / "vault-backups" / f"vault-{stamp}.json"
    try:
        summary = write_backup(vault, path)
    except BackupError as exc:
        _ch.error(str(exc))
        raise typer.Exit(1) from None
    _ch.success(f"Backed up {summary['items']} item(s) → {summary['path']}")
    skipped = summary.get("skipped_unreadable") or []
    if skipped:
        _ch.warning(
            f"Left out {len(skipped)} item(s) that do not open under this vault's key on any "
            f"machine (sealed under an older key): {', '.join(skipped)}"
        )
        _ch.dim("  Nothing can restore those. Check them, then: navig vault delete <label>")
    _ch.dim("  Opens only with the recovery key. Copy it off this machine (NAS, USB, cloud).")


def vault_restore(
    backup: str = typer.Argument(..., help="Backup file written by `navig vault backup`"),
    into: str = typer.Option(..., "--into", help="EMPTY directory to restore the vault into"),
):
    """Restore a backup into an empty directory (reads the recovery key from a prompt/stdin)."""
    from navig_vault.backup import BackupError, restore_backup  # noqa: PLC0415

    from navig.platform.paths import resolve_user_path  # noqa: PLC0415

    key = _read_secret_input("Recovery key")
    try:
        summary = restore_backup(resolve_user_path(backup), key, resolve_user_path(into))
    except BackupError as exc:
        _ch.error(str(exc))
        raise typer.Exit(1) from None
    _ch.success(
        f"Restored {summary['items']} item(s) into {summary['vault_dir']} — every item decrypted once to prove it."
    )
    _ch.info(f"Next step: point NAVIG at it with NAVIG_VAULT_DIR={summary['vault_dir']}, then navig vault status")


# ── rotate ──────────────────────────────────────────────────────────────────


def vault_rotate(yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask first")):
    """Replace the vault master key (all items + keyslots re-wrapped atomically)."""
    vault = _vault()
    if not yes and not typer.confirm(
        "Re-wrap every item under a new master key? (backups made before this still open with the recovery key)"
    ):
        raise typer.Exit(1)
    passphrase = None
    if any(s.kind == "passphrase" for s in vault.keyring.slots()):
        passphrase = _read_secret_input("Vault passphrase").encode("utf-8")
    try:
        n = vault.rotate(new_passphrase=passphrase)
    except Exception as exc:  # noqa: BLE001 — the rotation rolled back; say why
        _ch.error(f"Rotation failed and was rolled back — nothing changed ({type(exc).__name__}: {exc})")
        raise typer.Exit(1) from None
    _ch.success(f"New master key in place; {n} item(s) re-wrapped.")
    _ch.info("Next step: navig vault backup")


# ── run ─────────────────────────────────────────────────────────────────────


def _parse_assignment(text: str, flag: str) -> tuple[str, str]:
    name, sep, ref = text.partition("=")
    if not sep or not name or not ref:
        _ch.error(f"{flag} expects NAME=vault://…, got {text!r}")
        raise typer.Exit(2)
    return name.strip(), ref.strip()


def _stderr(message: str) -> None:
    """Narration for `vault run`: stderr, so the child's stdout stays the child's."""
    from rich.console import Console  # noqa: PLC0415

    Console(stderr=True, highlight=False).print(message)


def _load_env_files(paths: list[str]) -> list:
    from navig_vault.env_file import EnvFileError, parse_env_file  # noqa: PLC0415

    from navig.platform.paths import resolve_user_path  # noqa: PLC0415

    parsed = []
    for item in paths:
        try:
            env = parse_env_file(resolve_user_path(item))
        except EnvFileError as exc:
            _ch.error(str(exc))
            raise typer.Exit(2) from None
        for issue in env.issues:
            text = f"{item}:{issue.line}: {issue.message}"
            if issue.severity == "error":
                _ch.error(text)
            else:
                _stderr(f"[yellow]⚠[/yellow] {text}")
        if env.errors:
            raise typer.Exit(2)
        parsed.append(env)
    return parsed


def vault_run(
    ctx: typer.Context,
    env: list[str] = typer.Option([], "--env", "-e", help="NAME=vault://… — export the secret as $NAME"),
    file: list[str] = typer.Option(
        [], "--file", "-f", help="NAME=vault://… — write it to a private temp file, export its PATH as $NAME"
    ),
    env_file: list[str] = typer.Option(
        [], "--env-file", help="A .env file whose vault:// values are resolved (repeatable; later wins)"
    ),
    no_override: bool = typer.Option(
        False, "--no-override", help="Keep inherited variables over the file's ORDINARY values"
    ),
    host: str = typer.Option("", "--host", help="Run on this configured host over SSH (env only)"),
):
    """Run a command with secrets injected — never on its command line.

    \b
    navig vault run --env-file .env -- npm run dev
    navig vault run -e PGPASSWORD=vault://hosts/cybesis-vps/db -- psql -h db -U app
    navig vault run -f KEY=vault://deploy/ssh_key -- ssh -i "$KEY" host
    navig vault run --host cybesis-vps -e TOKEN=vault://ci/token -- ./deploy.sh

    \b
    Precedence: -e/-f, then file values holding a reference (they always replace an
    inherited variable), then the file's ordinary values (override inherited ones
    unless --no-override), then the inherited environment.

    Every reference resolves BEFORE anything starts; one failure and nothing runs.
    Values reach the child through its environment (readable by the same user and
    root, never by `ps`) or a 0600 file deleted when the command exits. The .env
    file is never written. With --host the values travel over SSH stdin, nothing
    is written on the server.
    """
    from navig_vault.commands.vault_refs import resolver as _resolver  # noqa: PLC0415
    from navig_vault.env_file import build_environment, file_refs  # noqa: PLC0415
    from navig_vault.launch import CommandNotFound, private_dir, run_child, write_private  # noqa: PLC0415

    from navig.platform.paths import invocation_cwd  # noqa: PLC0415
    from navig_vault.resolution import MALFORMED, ResolutionError  # noqa: PLC0415

    command = list(ctx.args)
    if not command:
        _ch.error("Nothing to run.", "Usage: navig vault run --env-file .env -- <command> [args…]")
        raise typer.Exit(2)

    flag_env = [_parse_assignment(item, "--env") for item in env]
    flag_files = [_parse_assignment(item, "--file") for item in file]
    parsed = _load_env_files(env_file)

    # Fail closed: every reference is parsed and resolved before anything launches.
    malformed = [f for env_ in parsed for f in file_refs(env_) if f.error]
    if malformed:
        for f in malformed:
            _ch.error(f"Malformed reference {f.raw}: {f.error}")
        raise typer.Exit(2)
    res = _resolver("vault.run")
    wanted = [ref for _, ref in flag_env + flag_files] + [f.ref for env_ in parsed for f in file_refs(env_)]
    errors = res.resolve_all(wanted)
    if errors:
        for e in errors:
            _ch.error(f"{e.ref}: {e.code} — {e.message}")
        _ch.dim("  Nothing was started.")
        raise typer.Exit(2 if any(e.code == MALFORMED for e in errors) else 1)

    try:
        values = {name: res.resolve(ref).value for name, ref in flag_env}
        files = {name: res.resolve(ref).value for name, ref in flag_files}
        if host:
            # Only the files' own bindings travel — interpolated against an EMPTY base,
            # so nothing from this machine's environment leaks to the server.
            remote = build_environment(parsed, {}, res).env if parsed else {}
            raise typer.Exit(_run_on_host(host, command, {**remote, **values}, files))
        built = build_environment(parsed, dict(os.environ), res, override=not no_override)
    except ResolutionError as e:
        _ch.error(f"{e.ref}: {e.code} — {e.message}")
        raise typer.Exit(1) from None
    for warning in built.warnings:
        _stderr(f"[yellow]⚠[/yellow] {warning}")
    child_env = built.env
    child_env.update(values)

    try:
        with contextlib.ExitStack() as stack:
            if files:
                tmpdir = stack.enter_context(private_dir("navig-run-"))
                for name, value in files.items():
                    path = Path(tmpdir) / name.lower()
                    write_private(path, value)
                    child_env[name] = str(path)
            code = run_child(command, child_env, cwd=invocation_cwd())
    except CommandNotFound:
        _ch.error(f"Command not found: {command[0]}")
        code = 127
    raise typer.Exit(code)


def _run_on_host(host: str, command: list[str], values: dict[str, str], files: dict[str, str]) -> int:
    import shlex  # noqa: PLC0415

    from navig.config import get_config_manager  # noqa: PLC0415
    from navig.core.remote_secret_env import with_secret_env  # noqa: PLC0415
    from navig.discovery import ServerDiscovery  # noqa: PLC0415

    if files:
        _ch.error("--file is local only; on a host use --env (nothing is written on the server).")
        return 2
    cm = get_config_manager()
    if not cm.host_exists(host):
        _ch.error(f"Host not configured: {host}")
        return 2
    cmd, stdin = with_secret_env(shlex.join(command), values)
    disco = ServerDiscovery(cm.load_host_config(host))
    ok, out, err = disco._execute_ssh(cmd) if stdin is None else disco._execute_ssh(cmd, stdin=stdin)
    if out:
        print(out)  # noqa: T201 — the remote command's own output
    if err:
        print(err, file=sys.stderr)  # noqa: T201
    return 0 if ok else 1


def register(app: typer.Typer) -> None:
    app.command("status")(vault_status)
    app.command("backup")(vault_backup)
    app.command("restore")(vault_restore)
    app.command("rotate")(vault_rotate)
    app.command(
        "run",
        context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    )(vault_run)
    app.add_typer(recovery_app, name="recovery")
