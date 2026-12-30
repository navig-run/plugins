"""``navig deliverable`` — one spec in, a file out.

Exit codes follow navig's plugin contract: 2 for usage (typer's default), 1 for an operation
that failed, 0 otherwise. Every command answers ``--json`` as well as a Rich table, because the
agent is a caller too.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer

from navig_deliverables import ReportSpec, DeliverableError, list_templates, load_tokens
from navig_deliverables._paths import resolve_user_path
from navig_deliverables._sdk import ch, command_name
from navig_deliverables.recap import build_recap_spec
from navig_deliverables.render import available, build as render_build, emitter_for, UNBUILT

CMD = command_name("deliverable", "navig-deliverable")

app = typer.Typer(
    name="deliverable",
    help="📄  Turn one ReportSpec into a .docx or .pptx that opens cleanly in Word or PowerPoint.",
    no_args_is_help=True,
)

#: The starting point `spec` writes. Small on purpose: a starter that shows every block type
#: teaches nothing about structure, and a 200-line example is never read.
STARTER: dict = {
    "meta": {
        "title": "Untitled deliverable",
        "subtitle": "What this document decides",
        "author": "NAVIG Operator",
        "date": "",
        "locale": "en",
    },
    "template": "navig",
    "blocks": [
        {"type": "heading", "level": 1, "text": "Where we are"},
        {"type": "paragraph", "text": "One paragraph, in the operator's voice. No invention."},
        {"type": "bullets", "items": ["First fact", "Second fact", "Third fact"]},
        {"type": "heading", "level": 2, "text": "The numbers"},
        {
            "type": "table",
            "columns": ["Cohort", "Users", "Retained"],
            "rows": [["2026-09", 1512, "66.1%"]],
            "caption": "Retention by cohort",
            "evidence": [{"kind": "file", "ref": "docs/analytics/retention.csv", "locator": "8-14"}],
        },
        {
            "type": "chart",
            "kind": "column",
            "title": "Retained after 30 days (%)",
            "labels": ["Jul", "Aug", "Sep"],
            "series": [{"name": "Retained", "values": [61.2, 64.9, 66.1]}],
            "evidence": [{"kind": "file", "ref": "docs/analytics/retention.csv"}],
        },
    ],
}


# ── shared output helpers ──────────────────────────────────────────────────

def _table(*columns: tuple[str, dict]):
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2), header_style="bold")
    for name, kw in columns:
        table.add_column(name, **kw)
    return table


def _emit_json(data) -> None:  # noqa: ANN001
    typer.echo(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def _human_bytes(size: int) -> str:
    for unit in ("B", "KB", "MB"):
        if size < 1024 or unit == "MB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} MB"


def _fail(exc: Exception) -> None:
    ch.error(str(exc))
    raise typer.Exit(1)


# ── build ──────────────────────────────────────────────────────────────────

@app.command("build")
def build_cmd(
    spec_file: Path = typer.Argument(..., help="ReportSpec JSON file"),
    out: Optional[Path] = typer.Option(
        None, "--out", "-o", help="Output path (.docx or .pptx); default: beside the spec"
    ),
    template: Optional[str] = typer.Option(
        None, "--template", "-t", help="Template id, or a path to a tokens.json"
    ),
    strict: bool = typer.Option(
        False, "--strict", help="Refuse blocks whose figures have no `evidence`"
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result"),
) -> None:
    """Render a spec to a document, spreadsheet or deck."""
    spec_path = resolve_user_path(spec_file)
    try:
        spec = ReportSpec.from_json(spec_path)
        target = (
            resolve_user_path(out)
            if out
            else spec_path.with_suffix(".docx")
        )
        kind = emitter_for(target)
        if kind in UNBUILT:
            ch.error(f"the {kind} emitter is {UNBUILT[kind]}")
            ch.info(f"see `{CMD} doctor` for the formats this install can write")
            raise typer.Exit(1)
        tokens = load_tokens(template or spec.template)
        result = render_build(
            spec, target, tokens=tokens, strict=strict, base=spec_path.parent
        )
    except DeliverableError as exc:
        _fail(exc)
        return

    if json_out:
        _emit_json(result.to_dict())
        return

    for warning in result.warnings:
        ch.warning(warning)

    table = _table(
        ("Field", {"no_wrap": True}),
        ("Value", {}),
    )
    table.add_row("document", f"[bold]{result.path.name}[/bold]")
    table.add_row("format", result.kind)
    table.add_row("size", _human_bytes(result.size))
    table.add_row("blocks", str(result.blocks))
    if result.meta.get("slides"):
        table.add_row("slides", str(result.meta["slides"]))
    table.add_row(
        "citations",
        f"{spec.evidence_count()} block(s)",
    )
    table.add_row(
        "unverified",
        f"[yellow]{result.unverified}[/yellow]" if result.unverified else "[green]0[/green]",
    )
    ch.console.print(table)
    ch.success(f"wrote {result.path}")
    ch.info(f"open it: {result.path}")
    if result.unverified and not strict:
        ch.info(
            f"source the figures, or run with [bold]--strict[/bold] to refuse them: "
            f"{int(result.unverified)} block(s) uncited"
        )


# ── recap ──────────────────────────────────────────────────────────────────

@app.command("recap")
def recap_cmd(
    metrics: Optional[Path] = typer.Option(
        None, "--metrics", "-m", help="Metrics bundle JSON (omit to see the example bundle)"
    ),
    out: Optional[Path] = typer.Option(
        None, "--out", "-o", help="Output path; default: operator-ledger-<month>.docx"
    ),
    template: Optional[str] = typer.Option(None, "--template", "-t", help="Template id"),
    strict: bool = typer.Option(False, "--strict", help="Refuse figures with no evidence"),
    example: bool = typer.Option(False, "--example", help="Print the example bundle and exit"),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result"),
) -> None:
    """Build the monthly Operator Ledger — the ritual, as a document instead of a credit."""
    if example or metrics is None:
        bundle_path = Path(__file__).resolve().parents[1] / "examples" / "recap-metrics.json"
        typer.echo(bundle_path.read_text(encoding="utf-8"))
        if example:
            return
        ch.info("pass --metrics <file> to build one from your own numbers")
        return

    metrics_path = resolve_user_path(metrics)
    try:
        bundle = json.loads(metrics_path.read_text(encoding="utf-8"))
        spec = build_recap_spec(bundle, template=template or "navig")
        month = str(bundle.get("month") or "month")
        target = resolve_user_path(out) if out else Path.cwd() / f"operator-ledger-{month}.docx"
        tokens = load_tokens(template or spec.template)
        result = render_build(spec, target, tokens=tokens, strict=strict, base=metrics_path.parent)
    except DeliverableError as exc:
        _fail(exc)
        return
    except FileNotFoundError:
        ch.error(f"metrics bundle not found: {metrics_path}")
        raise typer.Exit(1) from None
    except json.JSONDecodeError as exc:
        ch.error(f"metrics bundle is not valid JSON: {exc}")
        raise typer.Exit(1) from None

    if json_out:
        _emit_json(result.to_dict())
        return

    for warning in result.warnings:
        ch.warning(warning)
    ch.success(f"{spec.title} → {result.path}")
    ch.info(f"{result.blocks} blocks · {_human_bytes(result.size)} · {result.unverified} unverified")
    ch.info("this month's answer to a credit grant: your own numbers, in a file you can send")


# ── validate ───────────────────────────────────────────────────────────────

@app.command("validate")
def validate_cmd(
    spec_file: Path = typer.Argument(..., help="ReportSpec JSON file"),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result"),
) -> None:
    """Check a spec without rendering it."""
    path = resolve_user_path(spec_file)
    try:
        spec = ReportSpec.from_json(path)
    except DeliverableError as exc:
        _fail(exc)
        return
    problems = spec.validate()
    unverified = spec.unverified()

    if json_out:
        _emit_json(
            {
                "path": str(path),
                "ok": not problems,
                "problems": problems,
                "blocks": len(spec.blocks),
                "unverified": unverified,
            }
        )
        raise typer.Exit(0 if not problems else 1)

    if problems:
        table = _table(("Problem", {}))
        for problem in problems:
            table.add_row(f"[red]✗[/red] {problem}")
        ch.console.print(table)
        ch.error(f"{len(problems)} problem(s) in {path.name}")
        raise typer.Exit(1)

    ch.success(f"{path.name}: {len(spec.blocks)} block(s), renders clean")
    if unverified:
        ch.warning(
            f"{len(unverified)} block(s) carry figures with no evidence: "
            + ", ".join(f"block {n}" for n in unverified)
        )


# ── spec (starter) ─────────────────────────────────────────────────────────

@app.command("spec")
def spec_cmd(
    out: Optional[Path] = typer.Option(
        None, "--out", "-o", help="Write the starter spec here (default: stdout)"
    ),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing file"),
) -> None:
    """Print a starter spec you can edit, or write it to a file."""
    payload = json.dumps(STARTER, indent=2, ensure_ascii=False)
    if out is None:
        typer.echo(payload)
        return
    target = resolve_user_path(out)
    if target.exists() and not force:
        ch.error(f"{target} already exists — pass --force to overwrite")
        raise typer.Exit(1)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(payload + "\n", encoding="utf-8")
    ch.success(f"wrote {target}")
    ch.info(f"edit it, then: {CMD} build {target.name} -o report.docx")


# ── templates ──────────────────────────────────────────────────────────────

@app.command("templates")
def templates_cmd(
    template_id: Optional[str] = typer.Argument(None, help="Show one template's tokens"),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result"),
) -> None:
    """List the brand templates (colours, fonts, type scale) available to build with."""
    templates = list_templates()
    if template_id:
        try:
            tokens = load_tokens(template_id)
        except DeliverableError as exc:
            _fail(exc)
            return
        if json_out:
            _emit_json(tokens.to_dict())
            return
        from rich.json import JSON

        ch.panel(JSON(json.dumps(tokens.to_dict())), title=f"template {tokens.id}")
        return

    if json_out:
        _emit_json([t.to_dict() for t in templates])
        return
    if not templates:
        ch.warning("no templates found — expected navig_deliverables/templates/*/tokens.json")
        raise typer.Exit(1)

    table = _table(
        ("Template", {"no_wrap": True}),
        ("Label", {"no_wrap": True}),
        ("Accent", {"no_wrap": True}),
        ("Heading font", {"no_wrap": True}),
        ("Body font", {}),
    )
    for tokens in templates:
        table.add_row(
            tokens.id,
            tokens.label,
            f"■ {tokens.color('accent')}",
            tokens.font("heading"),
            tokens.font("body"),
        )
    ch.console.print(table)
    ch.info(f"use one: {CMD} build spec.json -o report.docx --template {templates[0].id}")


# ── inspect ────────────────────────────────────────────────────────────────

@app.command("inspect")
def inspect_cmd(
    file: Path = typer.Argument(..., help="An existing .docx or .pptx"),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result"),
) -> None:
    """Read a built file back and report what it actually contains."""
    path = resolve_user_path(file)
    if not path.is_file():
        ch.error(f"not found: {path}")
        raise typer.Exit(1)
    suffix = path.suffix.lower()
    info: dict = {"path": str(path), "bytes": path.stat().st_size}

    try:
        if suffix == ".docx":
            import docx  # noqa: F401 — the same engine that wrote it reads it back

            document = docx.Document(str(path))
            info.update(
                {
                    "kind": "docx",
                    "paragraphs": len(document.paragraphs),
                    "tables": len(document.tables),
                    "images": len(document.inline_shapes),
                    "title": document.core_properties.title or "",
                    "author": document.core_properties.author or "",
                    "footer": document.sections[0].footer.paragraphs[0].text.strip(),
                }
            )
        elif suffix == ".pptx":
            import pptx

            deck = pptx.Presentation(str(path))
            charts = tables = 0
            for slide in deck.slides:
                for shape in slide.shapes:
                    charts += 1 if shape.has_chart else 0
                    tables += 1 if shape.has_table else 0
            info.update(
                {
                    "kind": "pptx",
                    "slides": len(deck.slides),
                    "charts": charts,
                    "tables": tables,
                    "width_in": round(deck.slide_width.inches, 3),
                    "height_in": round(deck.slide_height.inches, 3),
                }
            )
        else:
            ch.error(f"cannot inspect {suffix or 'a file with no suffix'} — .docx or .pptx")
            raise typer.Exit(1)
    except ImportError as exc:
        _fail(DeliverableError(f"inspect needs the emitter's engine: {exc}"))
        return

    if json_out:
        _emit_json(info)
        return
    table = _table(("Field", {"no_wrap": True}), ("Value", {}))
    for key, value in info.items():
        if key in ("path", "bytes"):
            continue
        table.add_row(key, str(value) if value else "[dim]—[/dim]")
    table.add_row("size", _human_bytes(int(info["bytes"])))
    ch.console.print(table)


# ── doctor ─────────────────────────────────────────────────────────────────

@app.command("doctor")
def doctor_cmd(
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result"),
) -> None:
    """Which emitters are usable here, and exactly what to install for the rest."""
    states = available()
    templates = list_templates()
    rows = []
    for kind in ("docx", "pptx", "xlsx"):
        ok, requirement = states[kind]
        note = (
            "ready"
            if ok
            else (UNBUILT[kind] if kind in UNBUILT else f"pip install 'navig-deliverables[{kind}]'")
        )
        rows.append({"format": kind, "ok": ok, "requirement": requirement, "fix": note})

    if json_out:
        _emit_json({"emitters": rows, "templates": [t.id for t in templates]})
        return

    table = _table(
        ("Format", {"no_wrap": True}),
        ("State", {"no_wrap": True}),
        ("Engine", {"no_wrap": True}),
        ("Fix / note", {}),
    )
    for row in rows:
        state = "[green]● ready[/green]" if row["ok"] else "[dim]○ missing[/dim]"
        table.add_row(row["format"], state, row["requirement"], "" if row["ok"] else row["fix"])
    ch.console.print(table)
    ch.info(f"templates: {', '.join(t.id for t in templates) or 'none found'}")
    if not states["docx"][0] and not states["pptx"][0]:
        ch.warning("no emitter is usable — install at least one before building")
    else:
        ch.info(f"try: {CMD} spec -o spec.json && {CMD} build spec.json -o report.docx")


def main() -> None:
    """Console-script entry point (``navig-deliverable``)."""
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
