"""`navig debrief` — visual presentation of work, plus the technical report.

House style: a Rich table per view, semantic colour, `--json` for scripts and
agents, and honest exit codes (2 = usage / not found, 1 = operation failed).

The group's own action is the primary UX: bare `navig debrief` builds the
**presentation** of the last session, `--plan` turns a proposal into a
presentation, and `--open`/`--export` work off what was just built. The
subcommands (`build` · `list` · `open` · `shot`) keep the original scrolling
report workflow untouched for existing consumers.
"""

from __future__ import annotations

import json
import sys
import webbrowser
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from navig_debrief import service
from navig_debrief.facts import DebriefError, session_index
from navig_debrief.render import fmt_duration, fmt_time

debrief_app = typer.Typer(
    name="debrief",
    help=(
        "Turn work into a visual presentation — bare `navig debrief` presents the "
        "last session, `--plan` presents a proposal; build/list/open/shot keep the "
        "technical report."
    ),
)
_console = Console()


def _fail(message: str, code: int = 1) -> None:
    _console.print(f"[red]✗[/red] {escape(message)}")
    raise typer.Exit(code)


def _print_presentation(manifest: dict) -> None:
    slides = manifest.get("presentationSlides") or []
    session = manifest.get("session") or {}
    exports = manifest.get("presentationExports") or []
    captures = manifest.get("presentationCaptures") or []
    mode = str(manifest.get("presentationMode") or "completed")
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("field", style="dim", no_wrap=True)
    table.add_column("value")
    title = str(session.get("title") or manifest.get("presentation") or "presentation")
    table.add_row("deck", f"{escape(title)} · {escape(mode)} · {len(slides)} slides")
    if session.get("durationMs"):
        table.add_row(
            "window",
            f"{fmt_time(session.get('startedAt') or '')} · {fmt_duration(session.get('durationMs'))}",
        )
    table.add_row("presentation", escape(str(manifest.get("presentation") or "")))
    if exports:
        table.add_row("exports", escape(", ".join(str(p) for p in exports)))
    if captures:
        table.add_row("captures", f"{len(captures)} page capture(s) under shots/")
    _console.print(table)


@debrief_app.callback(invoke_without_command=True)
def debrief_default(
    ctx: typer.Context,
    session: Annotated[
        Optional[str],
        typer.Option("--session", help="Session id (substring), 'last', or a transcript path."),
    ] = None,
    plan: Annotated[
        Optional[str],
        typer.Option("--plan", help="Proposed work to present (text; '-' reads stdin)."),
    ] = None,
    presentation: Annotated[
        Optional[Path],
        typer.Option("--presentation", help="presentation.json to render instead of generating one."),
    ] = None,
    story: Annotated[
        Optional[Path],
        typer.Option("--story", "-s", help="story.json enriching a completed-session deck."),
    ] = None,
    profile: Annotated[
        Optional[str],
        typer.Option("--profile", help="Deck profile: standard | board (4–6 slides)."),
    ] = None,
    technical: Annotated[
        bool, typer.Option("--technical", help="Append the developer evidence appendix.")
    ] = False,
    open_deck: Annotated[
        bool, typer.Option("--open", help="Open the presentation in the default browser.")
    ] = False,
    exports: Annotated[
        Optional[list[str]],
        typer.Option("--export", help="Export after building (repeatable): pdf."),
    ] = None,
    out: Annotated[
        Optional[Path], typer.Option("--out", "-o", help="Output folder (default ~/.navig/debrief/<id>).")
    ] = None,
    width: Annotated[int, typer.Option("--width", help="CSS pixel width for the deck and captures.")] = 1280,
    capture: Annotated[
        bool,
        typer.Option("--capture/--no-capture", help="Screenshot remote preview URLs into the deck."),
    ] = True,
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable result.")] = False,
) -> None:
    """Build the visual presentation (last session by default; proposals via --plan)."""
    if ctx.invoked_subcommand is not None:
        return

    export_list = [str(x) for x in (exports or [])]
    if any(str(x).strip().lower().lstrip(".") == "pdf" for x in export_list):
        if not service.shots_available():
            _fail("no Edge/Chrome found — install Microsoft Edge to export PDFs", code=1)
    if plan is not None and story is not None:
        _fail("--story enriches completed sessions; a proposal is presented from --plan/--presentation", code=2)
    if plan is not None and technical:
        _console.print(
            "[yellow]![/yellow] --technical has nothing to show on a proposal "
            "(there is no transcript evidence yet) — ignoring it."
        )
        technical = False
    if profile is not None and profile not in {"standard", "board"}:
        _fail(f"unknown profile {profile!r} — use standard or board", code=2)

    try:
        if plan is not None:
            from navig_debrief.narrate import author_plan
            from navig_debrief.presentation import presentation_to_raw

            prompt_text = sys.stdin.read() if plan.strip() == "-" else plan
            if presentation is not None:
                from navig_debrief.presentation import load_presentation

                deck = load_presentation(presentation)
                if deck.mode != "plan":
                    raise DebriefError(
                        f"{presentation} is a completed deck — drop --plan, or author a "
                        "mode=plan presentation"
                    )
            else:
                deck = author_plan(prompt_text)
            if profile is not None:
                raw = presentation_to_raw(deck)
                raw["profile"] = profile
                from navig_debrief.presentation import presentation_from_raw

                deck = presentation_from_raw(raw)
            manifest = service.build_plan(
                deck,
                out=out,
                exports=export_list or None,
                width=width,
                story_base=Path(presentation).resolve().parent if presentation else None,
            )
        else:
            manifest = service.build_presentation(
                session=session,
                out=out,
                story=story,
                presentation=presentation,
                profile=profile or "standard",
                technical=technical,
                capture=capture,
                exports=export_list or None,
                width=width,
            )
    except DebriefError as exc:
        _fail(str(exc), code=2)
    except Exception as exc:  # noqa: BLE001 — surface a build failure cleanly
        _fail(f"presentation failed: {exc}", code=1)

    if json_out:
        _console.print_json(json.dumps(manifest, ensure_ascii=False))
    else:
        if str(manifest.get("presentationMode")) == "plan":
            _console.print("[green]✓[/green] proposal presentation built [dim](proposed — not implemented)[/dim]")
        else:
            _console.print("[green]✓[/green] presentation built")
        _print_presentation(manifest)
        if not service.shots_available() and not (exports or []):
            _console.print("[dim]Tip: PDF export with --export pdf when Edge/Chrome is available.[/dim]")
        elif not (exports or []):
            _console.print(
                "[dim]Next:[/dim] [cyan]--open[/cyan] [dim]to present it, or[/dim] "
                "[cyan]--export pdf[/cyan] [dim]to take it with you[/dim]"
            )
        if open_deck and manifest.get("presentation"):
            webbrowser.open(Path(str(manifest["presentation"])).resolve().as_uri())
    if open_deck and json_out and manifest.get("presentation"):
        # --json is for scripts; opening is still honoured, just never printed over it.
        webbrowser.open(Path(str(manifest["presentation"])).resolve().as_uri())


def _print_manifest(manifest: dict) -> None:
    session = manifest.get("session") or {}
    stats = manifest.get("stats") or {}
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("field", style="dim", no_wrap=True)
    table.add_column("value")
    table.add_row("session", escape(str(session.get("title") or session.get("id") or "")))
    table.add_row("window", f"{fmt_time(session.get('startedAt') or '')} · {fmt_duration(session.get('durationMs'))}")
    table.add_row(
        "work",
        f"{stats.get('turns', 0)} turns · {stats.get('toolCalls', 0)} tool calls · "
        f"{stats.get('files', 0)} files · {stats.get('commands', 0)} commands",
    )
    table.add_row("report", escape(str(manifest.get("report"))))
    sections = manifest.get("sections") or []
    if sections:
        table.add_row("sections", f"{len(sections)} → " + escape(", ".join(sections)))
    shots = manifest.get("shots") or []
    if shots:
        table.add_row("shots", f"{len(shots)} PNG → " + escape(str(Path(shots[0]['path']).parent)))
    _console.print(table)


@debrief_app.command()
def build(
    session: Annotated[
        Optional[str],
        typer.Argument(help="Session id (substring), 'last', or a path to a .jsonl.zstd transcript."),
    ] = None,
    out: Annotated[
        Optional[Path], typer.Option("--out", "-o", help="Output folder (default ~/.navig/debrief/<id>).")
    ] = None,
    story: Annotated[
        Optional[Path], typer.Option("--story", "-s", help="story.json with agent-authored sections.")
    ] = None,
    width: Annotated[int, typer.Option("--width", help="CSS pixel width for the report and shots.")] = 1280,
    shots: Annotated[
        bool, typer.Option("--shots/--no-shots", help="Also capture PNGs with headless Edge/Chrome.")
    ] = True,
    open_report: Annotated[
        bool, typer.Option("--open", help="Open the report in the default browser.")
    ] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable result.")] = False,
) -> None:
    """Build a visual debrief of a session (facts from the transcript, prose from story.json)."""
    want_shots = shots
    if want_shots and not service.shots_available():
        want_shots = False
        _console.print("[yellow]![/yellow] no Edge/Chrome found — building HTML only "
                       "(rerun with a browser installed, or pass --no-shots).")
    try:
        manifest = service.build_report(
            session=session,
            out=out,
            story=story,
            width=width,
            shots=want_shots,
        )
    except DebriefError as exc:
        _fail(str(exc), code=2)
    except Exception as exc:  # noqa: BLE001 — surface a build failure cleanly
        _fail(f"build failed: {exc}", code=1)

    if json_out:
        _console.print_json(json.dumps(manifest, ensure_ascii=False))
    else:
        _console.print("[green]✓[/green] debrief built")
        _print_manifest(manifest)
        if not want_shots:
            _console.print("[dim]PNG export skipped — run `navig debrief shot` when a browser is available.[/dim]")
        if open_report:
            webbrowser.open(Path(str(manifest["report"])).resolve().as_uri())


@debrief_app.command("list")
def list_sessions(
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable list.")] = False,
    limit: Annotated[int, typer.Option("--limit", help="Maximum rows.")] = 20,
) -> None:
    """List recent DSH sessions a debrief can be built from."""
    rows = session_index(limit=max(1, limit), titles=True)
    if json_out:
        _console.print_json(json.dumps(rows, ensure_ascii=False))
        return
    if not rows:
        _console.print("[yellow]no sessions found[/yellow] — set DSH_HOME if they live elsewhere")
        return
    table = Table(box=None, show_header=True, padding=(0, 2), title="recent sessions", title_justify="left")
    table.add_column("id", style="cyan", no_wrap=True)
    table.add_column("title")
    table.add_column("cwd", style="dim")
    table.add_column("created", style="dim", no_wrap=True)
    for row in rows:
        table.add_row(
            str(row["id"]).removeprefix("session-")[:8],
            escape(str(row.get("title") or "—")),
            escape(str(row.get("cwd") or "—")),
            escape(fmt_time(str(row.get("createdAt") or ""))),
        )
    _console.print(table)
    # The list only exists to pick one; say how, where the operator is already looking.
    _console.print(
        "[dim]Next:[/dim] [cyan]navig debrief open <id>[/cyan] "
        "[dim]— build it if needed and open it[/dim]"
    )


@debrief_app.command("open")
def open_report(
    session: Annotated[Optional[str], typer.Argument(help="Session id, 'last', or transcript path.")] = None,
    story: Annotated[Optional[Path], typer.Option("--story", "-s", help="story.json.")] = None,
    width: Annotated[int, typer.Option("--width", help="CSS pixel width.")] = 1280,
) -> None:
    """Build (if needed) and open a session's debrief."""
    try:
        manifest = service.build_report(session=session, story=story, width=width, shots=False)
    except DebriefError as exc:
        _fail(str(exc), code=2)
    except Exception as exc:  # noqa: BLE001
        _fail(f"build failed: {exc}", code=1)
    target = Path(str(manifest["report"]))
    _console.print(f"[green]✓[/green] {escape(str(target))}")
    webbrowser.open(target.as_uri())


@debrief_app.command("shot")
def shot(
    session: Annotated[Optional[str], typer.Argument(help="Session id, 'last', or transcript path.")] = None,
    section: Annotated[
        Optional[list[str]],
        typer.Option("--section", help="Capture only these section ids (repeatable)."),
    ] = None,
    out: Annotated[
        Optional[Path], typer.Option("--out", "-o", help="Output folder (default ~/.navig/debrief/<id>).")
    ] = None,
    story: Annotated[
        Optional[Path], typer.Option("--story", "-s", help="story.json (keep curated sections in the shot).")
    ] = None,
    width: Annotated[int, typer.Option("--width", help="CSS pixel width.")] = 1280,
    dpr: Annotated[int, typer.Option("--dpr", help="Device pixel ratio (2 = retina, bigger files).")] = 1,
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable result.")] = False,
) -> None:
    """Capture PNGs for an existing (or freshly built) debrief."""
    if not service.shots_available():
        _fail("no Edge/Chrome found — install Microsoft Edge to capture PNGs", code=1)
    try:
        manifest = service.build_report(
            session=session,
            out=out,
            story=story,
            width=width,
            shots=True,
            dpr=dpr,
            sections=list(section) if section else None,
        )
    except DebriefError as exc:
        _fail(str(exc), code=2)
    except Exception as exc:  # noqa: BLE001
        _fail(f"capture failed: {exc}", code=1)
    if json_out:
        _console.print_json(json.dumps(manifest.get("shots") or [], ensure_ascii=False))
        return
    _console.print(f"[green]✓[/green] {len(manifest.get('shots') or [])} PNG(s)")
    for item in manifest.get("shots") or []:
        _console.print(
            f"  [cyan]{escape(str(item.get('id')))}[/cyan]  "
            f"[dim]{item.get('width')}×{item.get('height')}[/dim]  {escape(str(item.get('path')))}"
        )
