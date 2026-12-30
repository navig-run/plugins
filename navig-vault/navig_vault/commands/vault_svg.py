"""`navig vault export --svg | open | import | opener` — secrets sealed inside an SVG picture.

A portable, passphrase-sealed backup of the vault, or a way to hand one password to
someone. The engine lives in navig-vault (``navig_vault.svg`` / ``svg_export`` /
``transfer``) and is shared with the standalone ``nv`` command, so the two behave the same.

Registered on ``vault_app`` by ``navig_vault.commands.vault`` (``register(vault_app)``).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import typer

from navig_vault._compat import get_console
from navig_vault._compat import lazy_import

_ch = lazy_import("navig.console_helper")
_vault_mod = lazy_import("navig.vault")

SVG_PASSPHRASE_ENV = "NAVIG_VAULT_SVG_PASSPHRASE"


def _table():
    from rich.table import Table

    return Table(box=None, show_header=True, padding=(0, 2))


def _engine():
    """The SVG modules, or a clear exit when the installed navig-vault predates them."""
    try:
        from navig_vault import svg, svg_export, transfer
    except ImportError:
        _ch.error("This navig-vault is too old for SVG exports.")
        _ch.info("Update it: pip install -U navig-vault")
        raise typer.Exit(1) from None
    return svg, svg_export, transfer


def _passphrase(*, confirm: bool) -> str:
    """Env var or a hidden prompt — a passphrase is never taken on the command line."""
    val = os.environ.get(SVG_PASSPHRASE_ENV)
    if val:
        return val
    if not sys.stdin.isatty():
        _ch.error(f"A passphrase is needed — set {SVG_PASSPHRASE_ENV} when running without a terminal.")
        raise typer.Exit(2)
    val = typer.prompt("Passphrase", hide_input=True, confirmation_prompt=confirm)
    if not val.strip():
        _ch.error("The passphrase must not be empty.")
        raise typer.Exit(2)
    return val


def vault_export(
    refs: list[str] | None = typer.Argument(None, help="Labels, ids or providers to export"),
    svg_format: bool = typer.Option(False, "--svg", help="Seal into an SVG picture (required)"),
    all_items: bool = typer.Option(False, "--all", help="Export the whole vault"),
    each: bool = typer.Option(False, "--each", help="One SVG per item, each with its own passphrase"),
    out: str | None = typer.Option(None, "--out", "-o", help="Output file (with --each: a folder)"),
    cover: str | None = typer.Option(None, "--cover", help="Use your own SVG picture"),
    choose_passphrase: bool = typer.Option(
        False, "--choose-passphrase", help=f"Type your own passphrase (or set {SVG_PASSPHRASE_ENV})"
    ),
    opener: bool = typer.Option(False, "--opener", help="Also write the offline opener page"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask before --all"),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format"),
):
    """Seal secrets into an SVG image — a portable backup, or a password to hand to someone."""
    from navig.platform.paths import invocation_cwd, resolve_user_path

    if not svg_format:
        _ch.error("Choose a format: navig vault export --svg [LABEL ...] (the only format today).")
        raise typer.Exit(2)
    if bool(refs) == all_items:
        _ch.error("Name the items to export, or use --all for the whole vault.")
        raise typer.Exit(2)
    svg, svg_export, _transfer = _engine()
    if all_items and not yes:
        if not sys.stdin.isatty():
            _ch.error("Refusing to export the whole vault without --yes when there is no terminal.")
            raise typer.Exit(2)
        if not _ch.confirm_action("Export EVERY secret in the vault into one file?", default=False):
            raise typer.Exit(1)
    passphrase = _passphrase(confirm=True) if choose_passphrase else None
    cover_text = None
    if cover:
        try:
            cover_text = resolve_user_path(cover).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            _ch.error(f"Cannot read the cover: {exc}")
            raise typer.Exit(1) from None
    target = resolve_user_path(out) if out else None
    single = target if (target is not None and not each) else None
    folder = target if (target is not None and each) else (single.parent if single else invocation_cwd())
    try:
        report = svg_export.export_svg(
            _vault_mod.get_vault(), None if all_items else list(refs or []), folder=Path(folder),
            out=single, each=each, passphrase=passphrase, cover=cover_text, with_opener=opener,
        )
    except (svg_export.ExportError, svg.VaultSvgError) as exc:
        _ch.error(str(exc))
        raise typer.Exit(3 if "matches" in str(exc) else 1) from None

    if json_output:
        print(json.dumps({
            "files": [{"path": str(f.path), "items": f.labels,
                       **({"passphrase": f.passphrase} if f.generated else {})} for f in report.files],
            "unreadable": report.unreadable,
            "opener": str(report.opener) if report.opener else None,
        }, indent=2))
        return
    # The passphrase is shown exactly once, so it must never be truncated: the table carries
    # bare file names (the folder goes on its own line) and the passphrase column has a floor.
    widest = max((len(f.passphrase) for f in report.files if f.generated), default=6)
    table = _table()
    table.add_column("File", style="cyan", overflow="fold")
    table.add_column("Items", justify="right", no_wrap=True)
    table.add_column("Passphrase", style="bold yellow", no_wrap=True, min_width=widest)
    for f in report.files:
        table.add_row(f.path.name, str(len(f.labels)), f.passphrase if f.generated else "[dim](yours)[/dim]")
    get_console().print(table)
    _ch.dim(f"Saved in {report.files[0].path.parent}")
    for label in report.unreadable:
        _ch.warning(f"Skipped {label}: it cannot be decrypted on this machine.")
    if report.opener:
        _ch.info(f"Opener page: {report.opener} — send it along to someone without navig.")
    _ch.warning("Passphrases are shown once. Send each by a DIFFERENT channel than the file.")
    _ch.dim("Open with: navig vault open <file.svg> · nv open <file.svg> · or https://navig.run/open in any browser")


def vault_open(
    file: str = typer.Argument(..., help="The vault SVG"),
    reveal: bool = typer.Option(False, "--reveal", help="Show the secret values"),
    save: str | None = typer.Option(None, "--save", help="Old unencrypted SVG Vault files: save the file here"),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format"),
):
    """Show what a vault SVG holds — writes nothing to your vault."""
    from navig.platform.paths import resolve_user_path

    svg, svg_export, transfer = _engine()
    path = resolve_user_path(file)
    try:
        text = svg_export.read_svg(path)
        info = svg.inspect(text)
        if info is None:
            _ch.error(f"{path.name} holds no vault export.")
            raise typer.Exit(1)
        if not info.sealed:
            legacy = svg.open_legacy(text)
            if json_output:
                print(json.dumps(info.public(), indent=2))
            else:
                _ch.warning("Unencrypted file (old SVG Vault format) — anyone could read it.")
                get_console().print(f"  {legacy.file_name}  [dim]{legacy.mime_type} · {legacy.size:,} bytes[/dim]")
            if save:
                dest = svg_export.save_file(resolve_user_path(save), legacy.file_name, legacy.data)
                _ch.success(f"Saved {dest}")
            elif not json_output:
                _ch.dim(f"Save it with: navig vault open {file} --save <folder>")
            return
        bundle = svg.open_svg(text, _passphrase(confirm=False))
    except (OSError, svg.VaultSvgError, svg_export.ExportError) as exc:
        _ch.error(str(exc))
        raise typer.Exit(1) from None

    if json_output:
        print(json.dumps({"exported_at": bundle.exported_at, "items": [
            {"label": e.get("label"), "kind": e.get("kind"), "provider": e.get("provider"),
             **({"fields": dict(transfer.describe(e))} if reveal else {})} for e in bundle.items]}, indent=2))
        return
    table = _table()
    table.add_column("Label", style="cyan", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Provider", style="green", no_wrap=True)
    # fold, never ellipsis: three no_wrap columns squeeze this one, and a revealed secret cut
    # to `sunset…` cannot be copied — the whole reason to pass --reveal.
    table.add_column("Secret", overflow="fold")
    for e in bundle.items:
        fields = transfer.describe(e)
        shown = "\n".join(f"{k}: {v if reveal else '********'}" for k, v in fields)
        table.add_row(str(e.get("label")), str(e.get("kind") or ""), str(e.get("provider") or "—"), shown)
    get_console().print(table)
    _ch.dim(f"{len(bundle.items)} item(s) · exported {bundle.exported_at or '?'}"
            + ("" if reveal else " · add --reveal to show secrets")
            + f" · keep them with: navig vault import {file}")


def vault_import(
    file: str = typer.Argument(..., help="The vault SVG"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be imported"),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format"),
):
    """Add the secrets from a vault SVG to this vault — never overwrites one you already have."""
    from navig.platform.paths import resolve_user_path

    svg, svg_export, transfer = _engine()
    path = resolve_user_path(file)
    try:
        text = svg_export.read_svg(path)
        info = svg.inspect(text)
        if info is None or not info.sealed:
            _ch.error(f"{path.name} is not a sealed vault export — nothing to import.")
            raise typer.Exit(1)
        bundle = svg.open_svg(text, _passphrase(confirm=False))
    except (OSError, svg.VaultSvgError) as exc:
        _ch.error(str(exc))
        raise typer.Exit(1) from None
    res = transfer.import_entries(_vault_mod.get_vault(), bundle.items, dry_run=dry_run)
    if json_output:
        print(json.dumps({"dry_run": dry_run, "restored": res.restored,
                          "skipped": res.skipped, "errors": res.errors}, indent=2))
    else:
        table = _table()
        table.add_column("Label", style="cyan", no_wrap=True)
        table.add_column("Result")
        done = "[green]● would import[/green]" if dry_run else "[green]● imported[/green]"
        for label in res.restored:
            table.add_row(label, done)
        for label in res.skipped:
            table.add_row(label, "[dim]○ already here — kept yours[/dim]")
        for msg in res.errors:
            label, _, why = msg.partition(": ")
            table.add_row(label, f"[red]✗ {why}[/red]")
        get_console().print(table)
        tail = " · run without --dry-run to import" if dry_run else ""
        _ch.dim(f"{len(res.restored)} {'to import' if dry_run else 'imported'} · "
                f"{len(res.skipped)} kept · {len(res.errors)} failed{tail}")
    if res.errors:
        raise typer.Exit(1)


def vault_opener(
    out: str = typer.Option("open-vault-svg.html", "--out", "-o", help="Where to write the page"),
):
    """Write the offline page that opens a vault SVG in any browser (for people without navig)."""
    from navig.platform.paths import resolve_user_path

    _svg, svg_export, _transfer = _engine()
    try:
        path = svg_export.write_opener(resolve_user_path(out))
    except svg_export.ExportError as exc:
        _ch.error(str(exc))
        raise typer.Exit(1) from None
    _ch.success(f"Wrote {path}")
    _ch.dim("Send it with the SVG. It decrypts in the browser, offline — nothing is uploaded.")


def register(app: typer.Typer) -> None:
    app.command("export")(vault_export)
    app.command("open")(vault_open)
    app.command("import")(vault_import)
    app.command("opener")(vault_opener)
