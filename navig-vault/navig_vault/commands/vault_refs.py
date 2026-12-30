"""`navig vault resolve | adopt | doctor | inject` — Secret Resolution for config files.

Registered onto ``vault_app`` by ``commands/vault.py`` (same pattern as
``vault_keys``). The engine is ``navig_vault.resolution`` / ``env_file`` /
``adopt`` / ``doctor`` / ``config_inject``; this module is presentation and exit
codes only. ``navig vault run --env-file`` lives with ``run`` in ``vault_keys``.

None of these verbs prints a secret value. ``resolve`` reports metadata and points
at ``navig vault get <ref> --reveal`` for the one deliberate way to see a value.

Exit codes: 0 ok · 1 a reference/vault/write failure · 2 usage, scope or a
malformed reference.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import typer

from navig_vault._compat import lazy_import

_ch = lazy_import("navig.console_helper")


def _vault():
    from navig.vault.core import get_vault  # noqa: PLC0415

    return get_vault()


def _federation_factory():
    """Federation through ``navig.vault.federation_client.client`` (one seam for every verb)."""
    def factory(_vault):
        from navig.vault.federation_client import client  # noqa: PLC0415

        return client()

    return factory


def resolver(actor: str):
    """A ``ReferenceResolver`` over this machine's vault, audited as *actor*."""
    from navig_vault.resolution import ReferenceResolver  # noqa: PLC0415

    return ReferenceResolver(actor=actor, federation=_federation_factory())


def _user_path(text: str) -> Path:
    from navig.platform.paths import resolve_user_path  # noqa: PLC0415

    return resolve_user_path(text)


def _table():
    from navig.console_helper import Table  # noqa: PLC0415

    return Table(box=None, show_header=True, padding=(0, 2))


_STATE = {
    "RESOLVED": "[green]● resolves[/green]",
    "ok": "[green]● ok[/green]",
    "info": "[dim]○ info[/dim]",
    "warning": "[yellow]⚠ warning[/yellow]",
    "error": "[red]✗ error[/red]",
}


# ── resolve ──────────────────────────────────────────────────────────────────


def _referenceable_labels() -> list[str]:
    """Labels a ``vault://`` reference can name on this machine — never a value.

    Federation bookkeeping (``federation/…``: device keys, the offline cache) is left
    out; a label only the authority holds is not listed (it is not this machine's).
    """
    return sorted({item.label for item in _vault()._store.list()
                   if item.label and not item.label.startswith("federation/")})


def vault_resolve(
    refs: list[str] = typer.Argument(None, help="vault://… references to check"),
    labels: bool = typer.Option(False, "--labels", help="List the labels a reference can name (no values)"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
):
    """Check that references resolve — metadata only, the value is never shown.

    \b
    navig vault resolve vault://openai/api_key vault://hosts/cybesis-vps/db
    navig vault resolve vault://ci/token --json
    navig vault resolve --labels --json      # what vault://… can point at (editor completion)
    """
    from navig_vault.resolution import MALFORMED, ResolutionError  # noqa: PLC0415

    if labels:
        names = _referenceable_labels()
        if as_json:
            _ch.emit_json({"labels": names})
        else:
            for name in names:
                _ch.console.print(f"vault://{name}", highlight=False, markup=False)
        raise typer.Exit(0)
    if not refs:
        _ch.error("Name at least one reference.", "Usage: navig vault resolve vault://<label> [--json]")
        raise typer.Exit(2)
    res = resolver("vault.resolve")
    rows = []
    for ref in refs:
        try:
            got = res.resolve(ref)
        except ResolutionError as exc:
            rows.append({"ref": ref, "ok": False, **exc.as_dict()})
            continue
        rows.append({"ok": True, **got.meta()})
    code = 0
    if any(r.get("code") == MALFORMED for r in rows):
        code = 2
    elif not all(r["ok"] for r in rows):
        code = 1
    if as_json:
        _ch.emit_json({"references": rows, "ok": code == 0})
        raise typer.Exit(code)
    table = _table()
    table.add_column("Reference", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Source", no_wrap=True)
    table.add_column("Version", no_wrap=True)
    table.add_column("Detail")
    table.add_column("Next step", no_wrap=True)
    for r in rows:
        if r["ok"]:
            table.add_row(r["ref"], _STATE["RESOLVED"], r["source"], str(r.get("version") or "—"),
                          f"label {r['label']}", f"navig vault get {r['ref']} --reveal")
        else:
            from navig_vault.doctor import _next_for  # noqa: PLC0415

            table.add_row(r["ref"], f"[red]✗ {r['code']}[/red]", "—", "—", r["message"],
                          _next_for(r["code"], r["ref"]))
    _ch.console.print(table)
    if code == 0:
        _ch.info("Next step: navig vault run --env-file .env -- <command>")
    raise typer.Exit(code)


# ── doctor ───────────────────────────────────────────────────────────────────


def vault_doctor(
    path: str = typer.Argument(".", help="A config file or a project directory"),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="Look in subdirectories too"),
    exclude: list[str] = typer.Option([], "--exclude", help="Glob of paths to skip (repeatable)"),
    strict: bool = typer.Option(False, "--strict", help="Exit 1 on warnings too (for CI)"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
):
    """Check a project's config references: resolvable, shadowed, plaintext — read-only.

    \b
    navig vault doctor                 # .env* and config files in this directory
    navig vault doctor ./app -r --strict --json
    """
    from navig_vault.doctor import inspect_references  # noqa: PLC0415
    from navig_vault.scan import ScopeError  # noqa: PLC0415

    try:
        report = inspect_references(_user_path(path), recursive=recursive, excludes=tuple(exclude),
                                    resolver=resolver("vault.doctor"))
    except ScopeError as exc:
        _ch.error(str(exc))
        raise typer.Exit(2) from None
    code = report.exit_code(strict=strict)
    if as_json:
        _ch.emit_json({**report.as_dict(), "exit_code": code})
        raise typer.Exit(code)
    c = report.counts()
    table = _table()
    table.add_column("File", no_wrap=True)
    table.add_column("Key", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Code", no_wrap=True)
    table.add_column("Detail")
    table.add_column("Next step", no_wrap=True)
    for f in report.findings:
        where = f"{f.file}:{f.line}" if f.line else f.file
        detail = f.message if not f.ref else f"{f.ref} — {f.message}"
        table.add_row(where, f.key or "—", _STATE.get(f.severity, f.severity), f.code, detail, f.next or "—")
    if report.findings:
        _ch.console.print(table)
    _ch.console.print(
        f"[dim]{c['files']} file(s) · {c['resolved']} resolved · {c['failed']} failed · "
        f"{c['plaintext']} plaintext · {c['shadowed']} shadowed[/dim]"
    )
    if not report.files:
        _ch.info("No .env or config file here.", "Point it at a file, or add -r for subdirectories.")
    elif c["errors"]:
        _ch.error("Some references would not resolve — `vault run` would refuse to start.")
    elif c["plaintext"]:
        _ch.info(f"Next step: navig vault adopt {path}{' -r' if recursive else ''} --dry-run")
    else:
        _ch.success("Every reference resolves.")
    raise typer.Exit(code)


# ── adopt ────────────────────────────────────────────────────────────────────


def _print_plan(plan) -> None:
    table = _table()
    table.add_column("File", no_wrap=True)
    table.add_column("Key", no_wrap=True)
    table.add_column("Detected", no_wrap=True)
    table.add_column("Action", no_wrap=True)
    table.add_column("Reference")
    action_style = {"adopt": "[green]● move to vault[/green]", "reuse": "[green]● reuse stored[/green]",
                    "conflict": "[red]✗ conflict[/red]", "skip": "[dim]○ skipped[/dim]"}
    for fp in plan.files:
        if fp.error:
            table.add_row(fp.rel, "—", "—", "[red]✗ not touched[/red]", fp.error)
        for c in fp.candidates:
            ref = c.ref if not c.note or c.action != "conflict" else f"{c.ref} — {c.note}"
            table.add_row(f"{fp.rel}:{c.line}", c.key, f"{c.detection.level} ({c.detection.reason})",
                          action_style.get(c.action, c.action), ref)
        for m in fp.manual:
            table.add_row(f"{fp.rel}:{m['line']}", m["key"], "—", "[yellow]⚠ by hand[/yellow]", m["reason"])
    for s in plan.structured:
        table.add_row(s["file"], s["key"], s["level"], "[yellow]⚠ by hand[/yellow]", s["reason"])
    _ch.console.print(table)
    ordinary = sum(len(fp.ordinary) for fp in plan.files)
    if ordinary:
        _ch.dim(f"  {ordinary} ordinary value(s) left as they are.")


def _parse_labels(items: list[str]) -> dict[str, str]:
    out = {}
    for item in items:
        key, sep, ref = item.partition("=")
        if not sep or not key.strip() or not ref.strip().startswith("vault://"):
            _ch.error(f"--label expects KEY=vault://…, got {item!r}")
            raise typer.Exit(2)
        out[key.strip()] = ref.strip()
    return out


def vault_adopt(
    path: str = typer.Argument(..., help="A .env file, or a directory of them"),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="Look in subdirectories too"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the plan; change nothing"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Apply without asking (needed without a terminal)"),
    interactive: bool = typer.Option(False, "--interactive", "-i", help="Confirm each value separately"),
    project: str = typer.Option(None, "--project", help="Project name in vault://projects/<project>/… "
                                                        "(default: the git repo or directory name)"),
    include_possible: bool = typer.Option(False, "--include-possible",
                                          help="Also move values only weakly suspected to be secrets"),
    only: list[str] = typer.Option([], "--only", help="Adopt only this KEY (repeatable)"),
    label: list[str] = typer.Option([], "--label", help="KEY=vault://… — store KEY at this reference"),
    exclude: list[str] = typer.Option([], "--exclude", help="Glob of paths to skip (repeatable)"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
):
    """Move plaintext secrets from .env files into the vault; leave vault:// references behind.

    \b
    navig vault adopt .env --dry-run
    navig vault adopt . -r                  # every .env* below here, asks first
    navig vault adopt .env --only STRIPE_KEY --yes

    Secrets are stored and read back BEFORE any file changes; files are rewritten
    in place (comments and layout kept, no backup copy). The old value stays in
    git history if the file was ever committed — rotate it at the provider.
    """
    from navig_vault.adopt import ADOPT, REUSE, SKIP, AdoptError, apply_adoption, plan_adoption  # noqa: PLC0415
    from navig_vault.scan import ScopeError  # noqa: PLC0415

    labels = _parse_labels(label)
    vault = _vault()
    try:
        plan = plan_adoption(_user_path(path), vault, project=project, recursive=recursive,
                             excludes=tuple(exclude), include_possible=include_possible,
                             only=tuple(only), labels=labels)
    except (ScopeError, ValueError) as exc:
        _ch.error(str(exc))
        raise typer.Exit(2) from None
    except Exception as exc:  # noqa: BLE001 — locked vault etc.: the class, never a value
        _ch.error(f"Could not plan the migration ({type(exc).__name__}: {exc})")
        raise typer.Exit(1) from None

    tty = sys.stdin is not None and sys.stdin.isatty()
    if not as_json:
        if not plan.files and not plan.structured:
            _ch.info("No .env file here.", "Point it at a file, or add -r for subdirectories.")
            raise typer.Exit(0)
        _print_plan(plan)
    selected = plan.selected()
    if dry_run or not selected:
        if as_json:
            _ch.emit_json({**plan.as_dict(), "applied": False})
        elif not selected:
            _ch.info("Nothing to move.")
        else:
            _ch.info(f"Dry run — nothing changed. Apply with: navig vault adopt {path}"
                     f"{' -r' if recursive else ''} --yes")
        raise typer.Exit(0)
    if interactive and tty and not as_json:
        for fp in plan.files:
            for c in fp.candidates:
                if c.action in (ADOPT, REUSE) and not typer.confirm(f"{fp.rel}: {c.key} → {c.ref}?", default=True):
                    c.action = SKIP
        selected = plan.selected()
        if not selected:
            _ch.info("Nothing selected — nothing changed.")
            raise typer.Exit(0)
    if not yes:
        if not tty:
            if as_json:
                _ch.emit_json({**plan.as_dict(), "applied": False})
            else:
                _ch.warning("Not applied: no terminal to confirm on. Re-run with --yes to apply.")
            raise typer.Exit(0)
        files = len({fp.rel for fp in plan.files for c in fp.candidates if c in selected})
        if not typer.confirm(f"Store {len({c.label for c in selected})} secret(s) in the vault and rewrite "
                             f"{files} file(s)?", default=False):
            _ch.info("Nothing changed.")
            raise typer.Exit(0)

    try:
        apply_adoption(plan, vault)
    except (AdoptError, OSError) as exc:
        # An OSError is a file swap that failed (e.g. the file is open in an editor):
        # the secrets are already in the vault, so re-running adopt finishes the rewrite.
        if isinstance(exc, OSError):
            exc = AdoptError(f"a file could not be replaced ({type(exc).__name__}) — the secrets are "
                             "stored; close the file and run adopt again to finish")
        if as_json:
            _ch.emit_json({**plan.as_dict(), "applied": False, "error": str(exc)})
        else:
            _ch.error(str(exc))
        raise typer.Exit(1) from None
    if as_json:
        _ch.emit_json({**plan.as_dict(), "applied": True})
        raise typer.Exit(0)
    for fp in plan.files:
        if not fp.result:
            continue
        if fp.result.startswith("changed"):
            _ch.warning(f"{fp.rel}: {fp.result}")
            continue
        _ch.success(f"{fp.rel}: {fp.result}")
        if fp.git.get("committed"):
            _ch.warning(
                f"{fp.rel} was committed to git: the old value(s) are still in its history.",
                "Rotate them at the provider, then: navig vault set <ref> --stdin",
            )
        elif fp.git.get("tracked"):
            _ch.warning(f"{fp.rel} is tracked by git: the plaintext was staged before — rotate it if it was pushed.")
    _ch.info(f"Next step: navig vault doctor {path}{' -r' if recursive else ''}")


# ── inject ───────────────────────────────────────────────────────────────────


def _write_output(target: Path, text: str, *, overwrite: bool) -> None:
    from navig_vault.launch import write_private  # noqa: PLC0415
    from navig_vault.scan import git_info  # noqa: PLC0415

    if target.is_symlink():
        raise ValueError(f"{target} is a link — name the real path")
    if not target.parent.is_dir():
        raise ValueError(f"{target.parent}: no such directory")
    if target.exists() and not overwrite:
        raise ValueError(f"{target} exists — pass --overwrite to replace it")
    git = git_info(target)
    if git["repo"] and not git["ignored"]:
        raise ValueError(f"{target} is inside a git work tree and not ignored — a resolved config "
                         "must never be committable; write it elsewhere or gitignore it first")
    if not target.exists():
        write_private(target, text)
        return
    tmp = target.with_name(f".{target.name}.navig-inject-{os.getpid()}.tmp")
    try:
        write_private(tmp, text)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def vault_inject(
    ctx: typer.Context,
    template: str = typer.Option(..., "--template", "-t", help="JSON, YAML, TOML, INI or .env template"),
    output: str = typer.Option(None, "--output", "-o", help="Write the resolved config here (owner-only, "
                                                            "never inside an un-ignored git tree)"),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace an existing --output file"),
    as_name: str = typer.Option("NAVIG_CONFIG_FILE", "--as",
                                help="With -- <command>: the variable that holds the temp file's path"),
    fmt: str = typer.Option(None, "--format", help="json|yaml|toml|ini|env (default: from the extension)"),
    check: bool = typer.Option(False, "--check", help="Resolve and validate only; write nothing"),
):
    """Resolve a config template's references for a program that needs a FILE.

    \b
    navig vault inject -t config.yaml -- ./server --config {file}
    navig vault inject -t settings.toml --as APP_SETTINGS -- python app.py
    navig vault inject -t config.yaml -o /run/app/config.yaml
    navig vault inject -t config.json --check

    With -- <command> the resolved file lives in a private temp directory only while
    the command runs ({file} and $NAVIG_CONFIG_FILE name it), then it is deleted.
    A file is less private than an environment variable: any process running as you
    can read it while it exists. Prefer `navig vault run --env-file` when the program
    takes environment variables.
    """
    from navig_vault.config_inject import InjectError, dump, load_file, references_in, substitute  # noqa: PLC0415
    from navig_vault.launch import CommandNotFound, private_dir, run_child, write_private  # noqa: PLC0415

    from navig.platform.paths import invocation_cwd  # noqa: PLC0415
    from navig_vault.resolution import ResolutionError  # noqa: PLC0415

    command = list(ctx.args)
    modes = sum(bool(x) for x in (output, command, check))
    if modes != 1:
        _ch.error("Choose one: --output PATH, --check, or -- <command> …")
        raise typer.Exit(2)
    path = _user_path(template)
    try:
        data, kind = load_file(path, fmt)
    except InjectError as exc:
        _ch.error(f"{path.name}: {exc}" if path.name not in str(exc) else str(exc))
        raise typer.Exit(2) from None
    found = references_in(data)
    malformed = [f for f in found if f.error]
    if malformed:
        for f in malformed:
            _ch.error(f"{f.raw}: {f.error}")
        raise typer.Exit(2)
    res = resolver("vault.inject")
    errors = res.resolve_all([f.ref for f in found])
    if errors:
        for e in errors:
            _ch.error(f"{e.ref}: {e.code} — {e.message}")
        _ch.dim("  Nothing was written and nothing was started.")
        raise typer.Exit(1)
    try:
        text = dump(substitute(data, res), kind)
    except (InjectError, ResolutionError) as exc:
        _ch.error(str(exc))
        raise typer.Exit(1) from None
    n = len({f.ref.uri() for f in found})
    if check:
        _ch.success(f"{n} reference(s) resolve; the {kind.upper()} output parses back identically.")
        raise typer.Exit(0)
    if output:
        target = _user_path(output)
        try:
            _write_output(target, text, overwrite=overwrite)
        except (ValueError, OSError) as exc:
            _ch.error(str(exc))
            raise typer.Exit(2 if isinstance(exc, ValueError) else 1) from None
        _ch.success(f"Wrote {target} (owner-only) with {n} reference(s) resolved.")
        _ch.dim("  It holds plaintext secrets: delete it when the program no longer needs it.")
        raise typer.Exit(0)
    suffix = ".env" if kind == "env" else (path.suffix or f".{kind}")
    with private_dir("navig-inject-") as tmp:
        target = tmp / f"config{suffix}"
        write_private(target, text)
        env = dict(os.environ)
        env[as_name] = str(target)
        argv = [a.replace("{file}", str(target)) for a in command]
        try:
            code = run_child(argv, env, cwd=invocation_cwd())
        except CommandNotFound:
            _ch.error(f"Command not found: {command[0]}")
            code = 127
    raise typer.Exit(code)


def register(app: typer.Typer) -> None:
    app.command("resolve")(vault_resolve)
    app.command("doctor")(vault_doctor)
    app.command("adopt")(vault_adopt)
    app.command(
        "inject",
        context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    )(vault_inject)
