"""``navig pipeline`` — the content assembly line.

Chains the media plugin family into one flow: draft a post from a topic (or a
downloaded+transcribed clip), optionally voice it, and fan it out — each stage
provided by an independently installable plugin.

  navig pipeline status                                   what's wired right now
  navig pipeline run --topic "NAVIG v2 ships" --to x,telegram --dry-run
  navig pipeline run --topic "…" --to x,telegram --narrate     # + audio voiceover
  navig pipeline run --source clip.mp4 --to devto              # transcribe → post

Dry-run (default) drafts the real caption and previews the fan-out, but performs
no download / narration / publish. Pass --live to actually publish.
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import re
from pathlib import Path
from typing import Optional

import typer

from navig_sdk import console as ch
from navig_sdk.host import command_name

# The command a user types here: `navig pipeline` inside navig, `navig-pipeline` on its own.
CMD = command_name("pipeline")
_log = logging.getLogger(__name__)

pipeline_app = typer.Typer(
    name="content",
    help="🏭 Content production — download → transcribe → script → narrate → fan-out.",
    no_args_is_help=True,
)


@pipeline_app.callback()
def _content_root(ctx: typer.Context) -> None:
    # `navig pipeline` is the old name of `navig content` (both mount this same app).
    # Warn only when invoked as `pipeline`, and on STDERR so `--json` output stays parseable.
    if (ctx.info_name or "") == "pipeline":
        typer.echo("`navig pipeline` is deprecated — use `navig content` (same command).", err=True)

async def _in_cdp_loop(port: int | None, work):
    """Await ``work``, then detach this loop's CDP session BEFORE the loop closes.

    The browser session manager caches a Playwright bridge per port, opened inside the
    caller's ``asyncio.run``. Left attached, its driver pipes outlived that loop and were
    torn down later from another one (the final ``cdp_actions.stop``): every clip, reel and
    qa run ended in "I/O operation on closed pipe" + "unclosed transport" tracebacks —
    noise that buries a real failure. The browser itself keeps running; ``stop`` reaps it.
    """
    try:
        return await work
    finally:
        if port:
            try:
                from navig_browser.session_manager import get_session_manager

                await get_session_manager().release(port)
            except Exception as exc:  # noqa: BLE001 — a failed detach must not mask the result
                _log.debug("cdp session release on port %s failed: %s", port, exc)


_STATUS_GLYPH = {
    "ran": "[green]● ran[/green]",
    "preview": "[cyan]◆ preview[/cyan]",
    "skipped": "[dim]○ skipped[/dim]",
    "failed": "[red]✗ failed[/red]",
}


def _validate_kind(kind: str) -> None:
    """Reject a typo'd --kind up front. navig-text safely defaults an unknown kind to
    'draft', but a silent default hides the mistake — surface it here."""
    try:
        from navig_text.generation import KINDS
    except ImportError:
        return  # navig-text absent → the script stage reports it; don't block here
    if kind not in KINDS:
        ch.error(f"Unknown --kind {kind!r}", f"Use one of: {', '.join(KINDS)}")
        raise typer.Exit(2)


@pipeline_app.command("status")
def pipeline_status(as_json: bool = typer.Option(False, "--json")) -> None:
    """Show which assembly-line stages are wired (their plugin is installed)."""
    from navig_pipeline.pipeline import STAGE_PLUGIN, detect_capabilities

    caps = detect_capabilities()
    if as_json:
        ch.raw_print(_json.dumps({"stages": caps, "providers": STAGE_PLUGIN}, indent=2))
        return

    table = ch.create_table(
        columns=[
            {"name": "stage", "style": "cyan"},
            {"name": "provider", "style": "dim"},
            {"name": "status"},
        ],
    )
    for stage, provider in STAGE_PLUGIN.items():
        ok = caps.get(stage, False)
        table.add_row(stage, provider, "[green]● wired[/green]" if ok else f"[yellow]○ install {provider}[/yellow]")
    ch.print_table(table)
    ready = sum(1 for v in caps.values() if v)
    ch.dim(f"{ready}/{len(caps)} stages wired · {CMD} run --topic \"…\" --to x,telegram --dry-run")


@pipeline_app.command("run")
def pipeline_run(
    topic: Optional[str] = typer.Option(None, "--topic", "-t", help="What to write about (text-first)."),
    source: Optional[str] = typer.Option(None, "--source", help="A media URL/file to transcribe first."),
    to: str = typer.Option("x,telegram", "--to", help="Comma-separated networks to fan out to."),
    kind: str = typer.Option("social", "--kind", "-k", help="Post style: social | caption | brief | article."),
    narrate: bool = typer.Option(False, "--narrate", help="Also generate an audio voiceover (navig-audio)."),
    campaign: Optional[str] = typer.Option(None, "--campaign", help="UTM campaign slug."),
    url: Optional[str] = typer.Option(None, "--url", help="Canonical hub URL to link (gets UTM)."),
    dry_run: bool = typer.Option(
        True, "--dry-run/--live", help="Preview without side effects (default), or --live to publish."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit the run report as JSON."),
) -> None:
    """Run the assembly line from a topic (or a source clip) to a fanned-out post."""
    if not topic and not source:
        ch.error("Nothing to run", "Give a --topic \"…\" or a --source <url|file>")
        raise typer.Exit(2)

    networks = [p.strip() for p in to.split(",") if p.strip()]
    if not networks:
        ch.error("No networks", "Pass --to x,telegram (at least one)")
        raise typer.Exit(2)
    _validate_kind(kind)

    from navig_pipeline.pipeline import run_pipeline

    dry = dry_run
    with ch.create_spinner("Running the assembly line…"):
        try:
            report = asyncio.run(run_pipeline(
                topic=topic, source=source, to=networks, kind=kind,
                narrate=narrate, campaign=campaign, url=url, dry_run=dry,
            ))
        except Exception as exc:  # noqa: BLE001
            ch.error("Pipeline failed", str(exc))
            raise typer.Exit(1) from exc

    # A stage that failed is an error the ledger above already SHOWS; exiting 0 told
    # scripts — and any `navig apply` step watching the code — that the run succeeded.
    failed_stages = [s.name for s in report.stages if s.status == "failed"]
    publish_failed = False

    if as_json:
        ch.raw_print(_json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
        if failed_stages:
            raise typer.Exit(1)
        return

    # Stage ledger — every stage's outcome, nothing silent.
    table = ch.create_table(
        columns=[
            {"name": "stage", "style": "cyan"},
            {"name": "status"},
            {"name": "detail"},  # free-text column
        ],
    )
    for s in report.stages:
        table.add_row(s.name, _STATUS_GLYPH.get(s.status, s.status), s.detail)
    ch.print_table(table)

    if report.caption:
        ch.subheader("Drafted post")
        ch.raw_print(report.caption)
    if report.narration_path:
        ch.dim(f"🔊 voiceover: {report.narration_path}")

    if dry:
        ch.info("Dry run — nothing was published.", "Re-run with --live to publish.")
    else:
        total = len(report.receipts)
        ok = sum(1 for r in report.receipts if getattr(r, "ok", False))
        if total and ok == total:
            ch.success(f"Published to {ok}/{total} network(s)")
        elif ok:
            ch.warning(f"Published to {ok}/{total} network(s)", "Some networks failed — see the publish row above.")
            publish_failed = True
        else:
            ch.error("Published to 0 networks", "All targets failed (or none configured) — see the publish row above.")
            publish_failed = True

    # …and the human-readable path reports it the same way the --json one does.
    if failed_stages:
        ch.dim(f"{len(failed_stages)} stage(s) failed: {', '.join(failed_stages)}")
        raise typer.Exit(1)
    if publish_failed:
        raise typer.Exit(1)


@pipeline_app.command("telegram-import")
def pipeline_telegram_import(
    channel: str = typer.Argument(..., help="Channel/chat id or @username to import from."),
    mode: str = typer.Option("auto", "--mode", help="auto | files | links"),
    from_sender: Optional[str] = typer.Option(None, "--from", help="Only this sender's media (the bot)."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Max messages to scan/download."),
    preview: bool = typer.Option(False, "--preview", help="Scan only — counts, no side effects."),
    delete_after: bool = typer.Option(False, "--delete-after", help="Delete imported messages from the channel."),
    confirm: bool = typer.Option(False, "--confirm", help="Actually delete (needs --delete-after). Else dry-run."),
    skip_ocr: bool = typer.Option(False, "--skip-ocr", help="Skip slow video OCR."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Import a Telegram channel's media into the local library, then optionally delete the
    imported messages — verified-only (never deletes a message whose file isn't proven local)."""
    from navig_pipeline.telegram_import import preview_import, run_import

    if preview:
        rep = asyncio.run(preview_import(channel, mode=mode, from_sender=from_sender, limit=limit or 300))
        if as_json:
            ch.raw_print(_json.dumps(rep, indent=2, ensure_ascii=False))
            return
        if rep.get("error"):
            ch.error("Not ready", rep.get("setup_hint", ""))
            raise typer.Exit(2)
        ch.info(f"'{rep['title']}' — {rep['media_count']} media, {rep['link_count']} tiktok links "
                f"(mode: {rep['detected_mode']}) → would import {rep['would_import']}")
        return

    with ch.create_spinner("Importing from Telegram…"):
        rep = asyncio.run(run_import(channel, mode=mode, from_sender=from_sender, limit=limit,
                                     delete_after=delete_after, confirm_delete=confirm, skip_ocr=skip_ocr))
    if as_json:
        ch.raw_print(_json.dumps(rep, indent=2, ensure_ascii=False))
        return
    if rep.get("error"):
        ch.error("Not ready", rep.get("setup_hint", ""))
        raise typer.Exit(2)
    st = rep.get("status")
    if st == "empty":
        ch.warning("Nothing to import", rep.get("note", ""))
        return
    if st == "pipeline_failed":
        ch.error(f"Pipeline failed (exit {rep.get('pipeline_rc')})", (rep.get("pipeline_log") or "")[-400:])
        raise typer.Exit(1)
    kinds = ", ".join(f"{k}:{v}" for k, v in rep.get("by_kind", {}).items()) or "n/a"
    ch.success(f"Imported {rep['media']} media ({kinds}) → {rep['stage']}")
    d = rep.get("delete", {})
    if d.get("dry_run"):
        ch.info(f"DELETE DRY-RUN: {d['verified']}/{d['found']} messages verified in library. "
                f"Re-run with --delete-after --confirm to remove them.")
    elif d:
        ch.success(f"Cleaned channel: deleted {d['deleted']} verified message(s); "
                   f"{d.get('unverified_count', 0)} left unverified.")


@pipeline_app.command("schedule")
def pipeline_schedule(
    every: str = typer.Option(
        ..., "--every", "-e", help='Cadence — e.g. "every 7 days" or "0 9 * * 1" (Mon 09:00).'
    ),
    topic: Optional[str] = typer.Option(None, "--topic", "-t", help="What to write about."),
    source: Optional[str] = typer.Option(None, "--source", help="A media URL/file to transcribe first."),
    to: str = typer.Option("x,telegram", "--to", help="Comma-separated networks to publish to."),
    kind: str = typer.Option("social", "--kind", "-k", help="Post style."),
    narrate: bool = typer.Option(False, "--narrate", help="Also generate an audio voiceover."),
    campaign: Optional[str] = typer.Option(None, "--campaign", help="UTM campaign slug."),
    url: Optional[str] = typer.Option(None, "--url", help="Canonical hub URL to link."),
    name: Optional[str] = typer.Option(None, "--name", help="Cron job name (default: autopilot-<topic>)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the cron job without registering it."),
) -> None:
    """Autopilot — run + publish the assembly line on a recurring cadence.

    Registers a cron job that fires `navig pipeline run … --live` every cadence,
    so the pipeline re-drafts fresh content and fans it out hands-free. Manage the
    jobs with `navig cron list` / `navig cron remove <id>`.
    """
    if not topic and not source:
        ch.error("Nothing to schedule", "Give a --topic \"…\" or a --source <url|file>")
        raise typer.Exit(2)

    networks = [p.strip() for p in to.split(",") if p.strip()]
    if not networks:
        ch.error("No networks", "Pass --to x,telegram (at least one)")
        raise typer.Exit(2)
    _validate_kind(kind)

    from navig_pipeline.pipeline import autopilot_job_name, compose_run_command

    command = compose_run_command(
        topic=topic, source=source, to=networks, kind=kind,
        narrate=narrate, campaign=campaign, url=url,
    )
    job_name = autopilot_job_name(topic=topic, source=source, name=name)

    if dry_run:
        ch.info(
            f"Would schedule autopilot '{job_name}'",
            f"{every} → {command}",
        )
        ch.dim(f'Register it: navig cron add "{job_name}" "{every}" \'{command}\'')
        return

    # Register through the SAME gateway cron API `navig cron add` uses (no reinvention).
    # The PUBLIC seam, not core's private `navig.commands.cron._cron_base` — which is a
    # one-line wrapper over exactly this and was the only cross-package private import in
    # the plugin fleet. An underscore name is not a contract; it can be renamed without
    # notice, and the failure would land here as an ImportError at call time.
    # navig's import comes FIRST: without navig the daemon that runs the schedule does not
    # exist, and that — not a missing `requests`, which navig brings — is what to report.
    from navig.gateway_client import gateway_base_url

    import requests

    try:
        resp = requests.post(
            f"{gateway_base_url()}/cron/jobs",
            json={"name": job_name, "schedule": every, "command": command},
            timeout=5,
        )
    except requests.exceptions.RequestException:
        ch.error(
            "Gateway not reachable — can't schedule",
            "Start it (navig gateway start) and retry, or register manually:",
        )
        ch.dim(f'navig cron add "{job_name}" "{every}" \'{command}\'')
        raise typer.Exit(1) from None

    if resp.ok:
        ch.success(
            f"Autopilot scheduled: {job_name}",
            f"{every} → publishes to {', '.join(networks)}"
            + (" (with voiceover)" if narrate else ""),
        )
        ch.dim("Manage: navig cron list · navig cron remove <id> · navig pipeline schedule --dry-run to preview")
    else:
        ch.error("Could not schedule", (resp.text or "")[:200])
        raise typer.Exit(1)


@pipeline_app.command("reel")
def pipeline_reel(
    scenario: Path = typer.Argument(..., help="A scenario .md (the same format `navig audio` uses)."),
    lang: str = typer.Option(None, "--lang", "-l", help="Languages, e.g. fr,en. Default: the scenario's own."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output directory."),
    music: Optional[Path] = typer.Option(None, "--music", help="Music bed laid under the voice."),
    duck: float = typer.Option(-12.0, "--duck", help="How far to drop the bed, in dB."),
    size: str = typer.Option("1080x1920", "--size", help="Frame size."),
    fps: int = typer.Option(30, "--fps"),
    port: Optional[int] = typer.Option(None, "--port", help="Reuse a running `navig cdp` browser."),
    captions: bool = typer.Option(True, "--captions/--no-captions", help="Burn the subtitles in."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Cost and shot plan only. Spends nothing."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """🎬 Build a vertical reel per language — capture, narrate, caption, score.

    Picture is cut to the voice: each track's shots are scaled to exactly how long its
    narration turned out, so a cut never lands mid-sentence.

        navig pipeline reel promo/grid.fr.md --lang fr,en --music theme.mp3
        navig pipeline reel promo/grid.fr.md --dry-run
    """
    from navig_pipeline.reel import ReelError, detect_capabilities, plan_shots, scenario_for

    if not scenario.exists():
        ch.error(f"scenario not found: {scenario}")
        raise typer.Exit(2)
    try:
        width, height = (int(p) for p in size.lower().split("x", 1))
    except ValueError:
        ch.error(f"--size must look like 1080x1920, got {size!r}")
        raise typer.Exit(2) from None
    if music and not music.exists():
        ch.error(f"music bed not found: {music}")
        raise typer.Exit(2)

    caps = detect_capabilities()
    # A browser is needed only when a shot films a live URL — decided once the scenario is
    # read, below. Gating on it here refused every all-generated reel built without navig.
    can_capture = caps.pop("capture", True)
    missing = [name for name, ok in caps.items() if not ok]
    if missing and not dry_run:
        ch.error(
            f"cannot build a reel — missing: {', '.join(missing)}",
            "narrate needs navig-audio; assemble needs ffmpeg.",
        )
        raise typer.Exit(2)

    from navig_audio.podcast import cost as podcast_cost
    from navig_audio.podcast import scenario as podcast_scenario

    langs = [c.strip() for c in lang.split(",") if c.strip()] if lang else []
    out_dir = out or scenario.parent / "reels"

    try:
        primary = podcast_scenario.load(scenario)
    except Exception as exc:  # noqa: BLE001 - ScenarioError and friends carry the reason
        ch.error("Could not read the scenario", str(exc))
        raise typer.Exit(2) from exc
    if not langs:
        langs = [primary.lang]

    from navig_pipeline.clip import needs_capture

    if not dry_run and not can_capture and needs_capture(primary):
        ch.error(
            "cannot build a reel — missing: capture",
            "a url= shot films a live page, which needs a browser "
            "(navig-browser, the `film` extra).",
        )
        raise typer.Exit(2)

    # ── dry run: the shot plan and the bill, before a credit is spent ──────────
    if dry_run:
        payload: dict = {"languages": langs, "tracks": [], "estimate": None}
        try:
            estimate = podcast_cost.estimate(primary, langs)
            payload["estimate"] = estimate.to_dict() if hasattr(estimate, "to_dict") else None
        except Exception as exc:  # noqa: BLE001 - an offline plan is still useful
            payload["estimate_error"] = str(exc)
        for track in primary.tracks:
            # Nothing has been spoken yet, so cut against the billing estimate of ~15
            # characters a second — enough to show the plan, never used for a real cut.
            guess = max(1.0, track.billable_chars / 15.0)
            try:
                planned, note = plan_shots(track.shots, guess, track=f"{track.number:02d}")
            except ReelError as exc:
                ch.error(f"track {track.number:02d}", str(exc))
                raise typer.Exit(2) from exc
            payload["tracks"].append({
                "number": track.number, "title": track.title,
                "estimated_s": round(guess, 1),
                "shots": [p.to_dict() for p in planned],
                "note": note,
            })
        if json_out:
            ch.raw_print(_json.dumps(payload, indent=2))
            return
        table = ch.create_table(columns=[
            {"name": "track", "style": "cyan"},
            {"name": "≈ spoken", "justify": "right"},
            {"name": "shots", "justify": "right"},
            {"name": "sources", "style": "dim"},
        ])
        for row in payload["tracks"]:
            sources = ", ".join(
                (s["url"] or s["image"] or "?").split("/")[-1][:28] for s in row["shots"]
            )
            table.add_row(f"{row['number']:02d} {row['title'][:26]}",
                          f"{row['estimated_s']}s", str(len(row["shots"])), sources)
        ch.print_table(table)
        est = payload.get("estimate") or {}
        if est:
            ch.dim(f"≈ {est.get('total_credits', '?')} credits for {', '.join(langs)}")
        ch.dim("Dry run — nothing captured, nothing spent.")
        return

    # ── the real build ────────────────────────────────────────────────────────
    from navig_pipeline.reel import build_lang

    # Every requested language is resolved before anything is spent: a missing later
    # translation must stop the run before the first language is narrated (paid credits).
    paths: list[tuple[str, Path]] = []
    for code in langs:
        path = scenario if code == primary.lang else scenario_for(scenario, code)
        if not path.exists():
            ch.error(f"no scenario for {code!r} at {path.name}",
                     f"Create it first:  {command_name('audio')} translate {scenario.name} --to {code}")
            raise typer.Exit(2)
        paths.append((code, path))

    # A browser is started ONLY when a shot films a live URL (navig-browser, the `film` extra);
    # a reel of generated shots and stills needs no browser at all.
    owned_port: int | None = None
    active = port
    if active is None and needs_capture(primary):
        from navig_browser import cdp_actions

        launched = cdp_actions.new(app="chrome", headless=True,
                                   window_size=f"{width}x{height}")
        active = launched.get("port")
        owned_port = active
        if not active:
            ch.error("could not launch a browser to capture with", str(launched.get("error") or ""))
            raise typer.Exit(1)

    results = []
    try:
        for code, path in paths:
            ch.dim(f"── {code} ──")
            results.append(asyncio.run(_in_cdp_loop(active, build_lang(
                path, out_dir, lang=code, port=active, width=width, height=height,
                fps=fps, music=music, duck_db=duck, captions=captions,
                progress=ch.dim,
            ))))
    except ReelError as exc:
        ch.error("Reel build failed", str(exc))
        raise typer.Exit(1) from exc
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001 - provider / capture / ffmpeg all land here
        ch.error("Reel build failed", str(exc))
        raise typer.Exit(1) from exc
    finally:
        # Whatever happened, do not leave a browser we started running.
        if owned_port:
            try:
                from navig_browser import cdp_actions

                cdp_actions.stop(port=owned_port)
            except Exception:  # noqa: BLE001
                pass

    if json_out:
        ch.raw_print(_json.dumps([r.to_dict() for r in results], indent=2))
        return
    table = ch.create_table(columns=[
        {"name": "lang", "style": "cyan"},
        {"name": "file"},
        {"name": "length", "justify": "right"},
        {"name": "shots", "justify": "right"},
        {"name": "credits", "justify": "right"},
    ])
    for r in results:
        table.add_row(r.lang, r.path.name if r.path else "—",
                      f"{r.duration_s:.1f}s", str(r.shots), str(r.credits_spent))
    ch.print_table(table)
    for r in results:
        for note in r.notes:
            ch.dim(f"⚠ {note}")
    ch.success(f"{len(results)} reel(s) in {out_dir}")


@pipeline_app.command("clip")
def pipeline_clip(
    shotlist: Path = typer.Argument(..., help="A shotlist .md — a scenario with picture and no speech."),
    audio: Optional[Path] = typer.Option(None, "--audio", "-a", help="The track to cut to. Overrides the frontmatter's `audio:`."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output directory."),
    look: Optional[str] = typer.Option(None, "--look", help="Format preset. Overrides the frontmatter's `look:`."),
    size: str = typer.Option("1080x1920", "--size", help="Frame size."),
    fps: int = typer.Option(30, "--fps"),
    captions: Optional[Path] = typer.Option(None, "--captions", help="An .srt/.ass to burn in (lyrics)."),
    model: Optional[str] = typer.Option(None, "--model", help="Replicate model for generated shots."),
    bpm: Optional[float] = typer.Option(None, "--bpm", help="Known tempo. A short cut has too few bars to detect one reliably."),
    audio_range: Optional[str] = typer.Option(None, "--range", help="Cut one passage of the track: START-END in seconds (e.g. 41.2-58.6). Overrides `audio_range:`."),
    port: Optional[int] = typer.Option(None, "--port", help="Reuse a running `navig cdp` browser."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Section plan and cost only. Spends nothing."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """🎵 Build a vertical clip cut to a track you already have — no narration.

    `reel` fits picture to a voice it renders. This fits picture to audio you supply, which
    is what a song needs. Pin the cuts to the music with `sections:` in the frontmatter,
    and bring your own grade with `look_spec:` if the built-in formats are not yours.

        navig pipeline clip sabdoza-01.md --dry-run
        navig pipeline clip sabdoza-01.md --audio mix.mp3 --look broadcast
    """
    from navig_pipeline.clip import (
        ClipError,
        audio_duration,
        detect_capabilities,
        generated_count,
        needs_capture,
        plan_sections,
        preflight,
        resolve_audio,
        resolve_overlays,
        resolve_range,
        resolve_video_settings,
        resolve_beats,
        window_grid,
    )
    from navig_pipeline.reel import DEFAULT_REPLICATE_MODEL

    if not shotlist.exists():
        ch.error(f"shotlist not found: {shotlist}")
        raise typer.Exit(2)
    try:
        width, height = (int(p) for p in size.lower().split("x", 1))
    except ValueError:
        ch.error(f"--size must look like 1080x1920, got {size!r}")
        raise typer.Exit(2) from None

    from navig_audio.podcast import scenario as podcast_scenario

    try:
        episode = podcast_scenario.load(shotlist)
    except Exception as exc:  # noqa: BLE001 - ScenarioError and friends carry the reason
        ch.error("Could not read the shotlist", str(exc))
        raise typer.Exit(2) from exc

    window_override: Optional[tuple[float, float]] = None
    if audio_range:
        try:
            lo, hi = (float(part) for part in audio_range.replace(" ", "").split("-", 1))
            window_override = (lo, hi)
        except ValueError:
            ch.error(f"--range must look like 41.2-58.6 (seconds), got {audio_range!r}")
            raise typer.Exit(2) from None

    try:
        track = resolve_audio(shotlist, episode, audio)
        # Tempo comes from the WHOLE track, then the window is taken from the result. A
        # short passage has too few bars to detect a tempo, and detecting on the excerpt
        # would make the dry run plan cuts the build would not reproduce.
        grid = resolve_beats(episode, track, bpm)
        window = resolve_range(episode, window_override)
        audio_s = audio_duration(track)
        if window is not None:
            start, end = window[0], min(window[1], audio_s)
            if start >= audio_s:
                ch.error(f"--range starts at {start:g}s but the track is {audio_s:.2f}s long")
                raise typer.Exit(2)
            audio_s = end - start
            grid = window_grid(grid, start, end)
            # The plan, the --json payload and the summary all report the CLAMPED window:
            # an end past EOF used to be planned on the track's length but printed as typed.
            window = (start, end)
        sections, notes = plan_sections(episode, audio_s, grid)
        # Resolved during the DRY RUN too, not only at build time. A mistyped overlay path
        # that passes the plan and fails the render is the one error the dry run exists to
        # catch, and it would surface only after the paid steps had already run.
        clip_overlays = resolve_overlays(shotlist, episode)
        # The look, the captions file and its style are applied after every shot is paid
        # for — so the plan checks them now, exactly as the build does before its first shot.
        preflight(episode, look_name=look, captions=captions, fps=fps)
    except ClipError as exc:
        ch.error("Could not plan the clip", str(exc))
        raise typer.Exit(2) from exc

    caps = detect_capabilities(episode)
    missing = [name for name, ok in caps.items() if not ok]
    if missing and not dry_run:
        ch.error(
            f"cannot build a clip — missing: {', '.join(missing)}",
            "assemble needs ffmpeg on PATH; capture needs a browser (only for url= shots).",
        )
        raise typer.Exit(2)

    out_dir = out or shotlist.parent / "out"
    to_generate = generated_count(sections)
    # Resolve the model HERE, not just at build time: a dry run naming the wrong model is
    # the one line the user reads before deciding to spend, and a shotlist that picks its
    # own model would have been reported as the default.
    try:
        chosen_model, video_input, image_key = resolve_video_settings(episode, model)
    except ClipError as exc:
        ch.error("Could not read the video settings", str(exc))
        raise typer.Exit(2) from exc

    if dry_run:
        from navig_pipeline.reel import shot_provider

        # Each generated shot is billed by ITS provider (`provider=` per shot), so the
        # preview counts them per provider instead of naming one model for them all.
        generated_by_provider: dict[str, int] = {}
        for s in sections:
            for sh in s.shots:
                if sh.prompt:
                    name = shot_provider(sh)
                    generated_by_provider[name] = generated_by_provider.get(name, 0) + 1
        payload = {
            "shotlist": str(shotlist), "audio": str(track),
            "audio_range": list(window) if window else None,
            "overlays": [{"clip": str(o.path), "mode": o.mode, "opacity": o.opacity,
                          "start": o.start, "tint": o.tint,
                          "window": list(o.window) if o.window else None}
                         for o in clip_overlays],
            "audio_s": round(audio_s, 3), "look": look or episode.meta.get("look"),
            "pinned": bool(episode.meta.get("sections") is not None),
            "generate": to_generate, "model": chosen_model or DEFAULT_REPLICATE_MODEL,
            "providers": generated_by_provider,
            "video_input": video_input, "video_image_key": image_key,
            "sections": [s.to_dict() for s in sections], "notes": notes,
            "beat": grid.to_dict() if grid is not None else None,
        }
        if json_out:
            ch.raw_print(_json.dumps(payload, indent=2))
            return
        table = ch.create_table(columns=[
            {"name": "section", "style": "cyan"},
            {"name": "start", "justify": "right"},
            {"name": "on screen", "justify": "right"},
            {"name": "shots", "justify": "right"},
            {"name": "picture", "style": "dim"},
        ])
        for s in sections:
            kinds = ", ".join(f"{sh.source}:{sh.seconds:.1f}s" for sh in s.shots)
            table.add_row(f"{s.number:02d} {s.title[:24]}", f"{s.start:.2f}s",
                          f"{s.seconds:.2f}s", str(len(s.shots)), kinds[:44])
        ch.print_table(table)
        where = f" [{window[0]:g}s–{window[1]:g}s of the track]" if window else ""
        ch.dim(f"{track.name}{where} — {audio_s:.2f}s, "
               f"cuts {'pinned' if payload['pinned'] else 'weighted'}")
        if grid is not None:
            ch.dim(f"beat: {grid.bpm:.1f}bpm · {len(grid.beats)} beats · "
                   f"{len(grid.downbeats)} downbeats · confidence {grid.confidence:.2f}")
        for o in clip_overlays:
            ch.dim(f"overlay: {o.path.name} · {o.mode} @ {o.opacity:g}"
                   + (f" · tint {o.tint}" if o.tint else "")
                   + (f" · from {o.start:g}s" if o.start else "")
                   + (f" · only {o.window[0]:g}-{o.window[1]:g}s" if o.window else " · WHOLE CLIP"))
        for note in notes:
            ch.dim(f"⚠ {note}")
        if to_generate:
            seeded = sum(1 for s in sections for sh in s.shots if sh.prompt and sh.image)
            for name, count in generated_by_provider.items():
                on = payload["model"] if name == "replicate" else name
                how = f"{count} shot(s) would be generated on {on}"
                ch.dim(f"{how} — a paid step. Check credit: "
                       f"{command_name('vault', 'navig-vault')} test {name}")
            if seeded:
                ch.dim(f"{seeded} seeded from a still — image-to-video")
        ch.dim("Dry run — nothing generated, nothing spent.")
        return

    from navig_pipeline.clip import build

    # A browser is started ONLY for a shotlist that actually films one. An all-generated
    # clip that launched Chrome would leave a window nobody asked for and nobody closes.
    # Filming drives a real browser through navig-browser (the `film` extra).
    owned_port: int | None = None
    active = port or 0
    if needs_capture(episode) and not port:
        from navig_browser import cdp_actions

        launched = cdp_actions.new(app="chrome", headless=True, window_size=f"{width}x{height}")
        active = launched.get("port")
        owned_port = active
        if not active:
            ch.error("could not launch a browser to capture with", str(launched.get("error") or ""))
            raise typer.Exit(1)

    try:
        result = asyncio.run(_in_cdp_loop(active, build(
            shotlist, track, out_dir, look_name=look, width=width, height=height,
            fps=fps, captions=captions, model=model, bpm=bpm,
            audio_range=window_override, port=active or 0,
            progress=ch.dim,
        )))
    except ClipError as exc:
        ch.error("Clip build failed", str(exc))
        raise typer.Exit(1) from exc
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001 - provider / capture / ffmpeg all land here
        ch.error("Clip build failed", str(exc))
        raise typer.Exit(1) from exc
    finally:
        if owned_port:
            try:
                from navig_browser import cdp_actions

                cdp_actions.stop(port=owned_port)
            except Exception:  # noqa: BLE001
                pass

    if json_out:
        ch.raw_print(_json.dumps(result.to_dict(), indent=2))
        return
    for note in result.notes:
        ch.dim(f"⚠ {note}")
    ch.success(
        f"{result.path.name if result.path else 'clip'} — {result.duration_s:.2f}s, "
        f"{width}x{height}, {result.shots} shot(s), {result.generated} generated",
        str(out_dir),
    )


@pipeline_app.command("captions")
def pipeline_captions(
    audio: Path = typer.Argument(..., help="The track to transcribe."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Where to write the .srt (default: next to the audio)."),
    language: Optional[str] = typer.Option(None, "--language", "-l", help="ISO code, e.g. ru/fr/en. Omit to let the model detect it — forcing the wrong one returns a placeholder, not a transcript."),
    offset: float = typer.Option(0.0, "--offset", help="Shift every timestamp by this many seconds — use the passage start when captioning an excerpt."),
    no_chunk: bool = typer.Option(False, "--no-chunk", help="One request for the whole file. Cheaper, and it silently loses dense passages on music — see the note in captions.py."),
    json_out: bool = typer.Option(False, "--json", help="Word-level timings as JSON instead of an .srt."),
) -> None:
    """✍️  Transcribe a track to an .srt — with word-level timings.

    `navig voice transcribe` gives you the words. This gives you the words *and when they
    land*, which is what a caption burn and a passage cut both need.

        navig pipeline captions track.mp3
        navig pipeline captions track.mp3 --json > words.json
    """
    from navig_pipeline.captions import CaptionError, to_srt, transcribe

    if not audio.exists():
        ch.error(f"audio not found: {audio}")
        raise typer.Exit(2)

    try:
        # No progress lines under --json: chunk notices on stdout make the output
        # unparseable, which is the whole point of the flag.
        transcript = transcribe(audio, language=language,
                                chunked=False if no_chunk else None,
                                progress=None if json_out else ch.dim)
    except CaptionError as exc:
        ch.error("Could not transcribe", str(exc))
        raise typer.Exit(1) from exc
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001 - httpx / provider errors land here
        ch.error("Could not transcribe", str(exc))
        raise typer.Exit(1) from exc

    if json_out:
        ch.raw_print(_json.dumps({
            "language": transcript.language,
            "duration_s": round(transcript.duration, 3),
            "text": transcript.text,
            "dropped": transcript.dropped,
            "words": [{"text": w.text, "start": round(w.start, 3), "end": round(w.end, 3)}
                      for w in transcript.words],
            "lines": [{"text": ln.text, "start": round(ln.start, 3), "end": round(ln.end, 3)}
                      for ln in transcript.lines],
        }, ensure_ascii=False, indent=2))
        return

    dst = out or audio.with_suffix(".srt")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(to_srt(transcript.lines, offset=offset), encoding="utf-8")
    for line in transcript.dropped:
        ch.dim(f"dropped a hallucinated credit line: {line!r}")
    ch.success(
        f"{dst.name} — {len(transcript.lines)} line(s), {transcript.word_count} word(s), "
        f"detected {transcript.language}",
        str(dst),
    )


@pipeline_app.command("hooks")
def pipeline_hooks(
    audio: Path = typer.Argument(..., help="The track to search for cuttable passages."),
    top: int = typer.Option(6, "--top", "-n", help="How many candidates to show."),
    min_s: float = typer.Option(10.0, "--min", help="Shortest passage, in seconds."),
    max_s: float = typer.Option(25.0, "--max", help="Longest passage, in seconds."),
    language: Optional[str] = typer.Option(None, "--language", "-l", help="ISO code. Omit to detect."),
    bpm: Optional[float] = typer.Option(None, "--bpm", help="Known tempo, so boundaries snap to a real grid."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """🎣 Rank the passages of a track worth cutting a short clip from.

    A shortlist for a person to choose from — NOT a prediction. It measures four things a
    hook actually has (repeated wording, word density, onset energy, clean phrase edges),
    reports each separately, and prints the words so the choice is made on lyrics.

    Feed a winner straight back in:

        navig pipeline hooks track.mp3
        navig pipeline clip shot.md --range 41.2-58.6
    """
    from navig_pipeline.captions import CaptionError, transcribe
    from navig_pipeline.hooks import rank

    if not audio.exists():
        ch.error(f"audio not found: {audio}")
        raise typer.Exit(2)
    if max_s <= min_s:
        ch.error(f"--max ({max_s:g}s) must be greater than --min ({min_s:g}s)")
        raise typer.Exit(2)

    try:
        transcript = transcribe(audio, language=language,
                                progress=None if json_out else ch.dim)
    except CaptionError as exc:
        ch.error("Could not transcribe", str(exc))
        raise typer.Exit(1) from exc
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        ch.error("Could not transcribe", str(exc))
        raise typer.Exit(1) from exc

    grid = None
    try:
        from navig_generate.media.beats import detect

        grid = detect(audio, bpm=bpm)
    except Exception as exc:  # noqa: BLE001 - the grid only refines boundaries
        ch.dim(f"no beat grid ({exc}) — boundaries stay where the words put them")

    passages = rank(transcript, audio, top=top, min_s=min_s, max_s=max_s, grid=grid)
    if not passages:
        ch.warning(
            f"no passage between {min_s:g}s and {max_s:g}s starts and ends on a phrase",
            "Widen the window with --min/--max, or the track may have no pauses to cut on.",
        )
        return

    if json_out:
        ch.raw_print(_json.dumps([{
            "start": round(p.start, 2), "end": round(p.end, 2),
            "duration_s": round(p.duration, 2), "score": round(p.score, 3),
            "parts": {k: round(v, 3) for k, v in p.parts.items()}, "text": p.text,
        } for p in passages], ensure_ascii=False, indent=2))
        return

    table = ch.create_table(columns=[
        {"name": "#", "justify": "right"},
        {"name": "passage", "style": "cyan"},
        {"name": "len", "justify": "right"},
        {"name": "score", "justify": "right"},
        {"name": "repeat", "justify": "right", "style": "dim"},
        {"name": "words/s", "justify": "right", "style": "dim"},
        {"name": "energy", "justify": "right", "style": "dim"},
    ])
    for n, p in enumerate(passages, start=1):
        table.add_row(
            str(n), f"{p.start:.1f}s–{p.end:.1f}s", f"{p.duration:.1f}s",
            f"{p.score:.2f}", f"{p.parts.get('repeat', 0):.2f}",
            f"{p.parts.get('density', 0):.2f}",
            # No audio means no energy signal — a dash, not a 0.00 that reads as a real zero.
            f"{p.parts['energy']:.2f}" if "energy" in p.parts else "—",
        )
    ch.print_table(table)
    for n, p in enumerate(passages, start=1):
        ch.dim(f"{n}. {p.text[:150]}")
    ch.dim(
        f"detected {transcript.language} · {transcript.word_count} words"
        + (f" · {grid.bpm:.1f}bpm" if grid is not None else "")
    )
    ch.dim("A shortlist, not a prediction — read the words and pick. "
           f"Then: {CMD} clip <shotlist>.md --range <start>-<end>")


@pipeline_app.command(
    "cast",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def pipeline_cast(
    ctx: typer.Context,
    out: Path = typer.Option(..., "--out", "-o", help="Where to write the .cast (asciicast v2)."),
    cols: int = typer.Option(44, "--cols", help="Terminal width the command renders for. ~44 fills a phone frame."),
    rows: int = typer.Option(40, "--rows", help="Terminal height reported to the command."),
    redact: list[str] = typer.Option([], "--redact", help="VALUE=REPLACEMENT, repeatable. Home dir, username, host and adb serials are redacted already."),
    allow: list[str] = typer.Option([], "--allow", help="An address that may appear (it is public). Repeatable."),
    title: Optional[str] = typer.Option(None, "--title", help="Title shown in the terminal bar."),
    timeout: float = typer.Option(600, "--timeout", help="Give up after this many seconds."),
    config_dir: Optional[Path] = typer.Option(None, "--config-dir", help="Run against a staged navig config (NAVIG_CONFIG_DIR) — keeps your real hosts and vault out of a public capture."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🎬 Capture a REAL command's output for the Reel Stage — once, replayable at any size.

    Everything after `--` is run as-is, at a phone-sized width, with colour forced on. The
    capture is redacted and refused if an IP or MAC address is still visible.

        navig pipeline cast -o quest.cast -- navig mobile quest tweaks quality
        navig pipeline cast -o apk.cast --redact com.bank.app=com.example.app -- navig mobile apps extract com.bank.app
    """
    from navig_pipeline.cast import CastError, capture, save

    argv = list(ctx.args)
    if not argv:
        ch.error("nothing to capture", f"Put the command after --:  {CMD} cast -o x.cast -- navig host list")
        raise typer.Exit(2)
    mapping: dict[str, str] = {}
    for item in redact:
        if "=" not in item:
            ch.error(f"--redact needs VALUE=REPLACEMENT, got {item!r}")
            raise typer.Exit(2)
        key, _, value = item.partition("=")
        mapping[key] = value
    try:
        cast, code = capture(argv, cols=cols, rows=rows, redactions=mapping,
                             allow=set(allow), title=title, timeout=timeout,
                             config_dir=config_dir)
    except CastError as exc:
        ch.error("Capture refused", str(exc))
        raise typer.Exit(1) from exc
    path = save(cast, out)
    if as_json:
        ch.raw_print(_json.dumps({"path": str(path), "exit": code, "events": len(cast.events),
                                  "seconds": round(cast.events[-1][0], 2) if cast.events else 0,
                                  "width": cast.width}, indent=2))
    else:
        secs = cast.events[-1][0] if cast.events else 0.0
        ch.success(f"Captured {len(cast.events)} lines over {secs:.1f}s → {path}")
        ch.dim(f"{cols} columns · redacted · use it as \"cast\": \"{path.name}\" in a stage scene")
    if code != 0:
        # The capture is kept — a refusal or an error can be exactly the point of a shot — but
        # the command's own failure is never reported as a clean capture.
        ch.warning(f"the command exited {code}", "Watch the cast before using it in a reel.")
        raise typer.Exit(code)


@pipeline_app.command("stage")
def pipeline_stage(
    scene: Path = typer.Argument(..., help="A stage scene .json (hook / terminal / telegram / outro segments)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output .html (default: <scene>.stage.html)."),
    open_it: bool = typer.Option(False, "--open", help="Open the page in your browser to preview."),
    guides: bool = typer.Option(False, "--guides", help="Preview with TikTok's UI-covered strips drawn."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """📱 Compile a scene into a self-contained, phone-sized page a reel or clip can film.

    In a reel scenario or clip shotlist, film one segment with:
        [shot: url="stage:ep04.scene.json#1" secs=4]

        navig pipeline stage ep04.scene.json --open
    """
    from rich.markup import escape

    from navig_pipeline.stage import StageError, build, load_scene, page_url

    try:
        page = build(scene, out)
        segments = load_scene(scene)["segments"]
    except StageError as exc:
        ch.error("Could not stage the scene", str(exc))
        raise typer.Exit(2) from exc
    urls = [page_url(page, seg=i) for i in range(len(segments))]
    if as_json:
        ch.raw_print(_json.dumps({"page": str(page), "segments": [
            {"index": i, "type": s["type"], "url": u} for i, (s, u) in enumerate(zip(segments, urls))
        ]}, indent=2))
        return
    table = ch.create_table(columns=[
        {"name": "#", "justify": "right"},
        {"name": "type", "style": "cyan"},
        {"name": "shot line"},
    ])
    for i, s in enumerate(segments):
        # escape(): a shot line is literally `[shot: …]`, which Rich would eat as a markup tag.
        table.add_row(str(i), s["type"], escape(f'[shot: url="stage:{scene.name}#{i}"]'))
    ch.print_table(table)
    ch.success(f"Staged {len(segments)} segment(s) → {page}")
    if open_it:
        import webbrowser

        webbrowser.open(page_url(page, guides=1 if guides else None))


def _cast_headers(scene: dict, base: Path) -> dict[int, dict]:
    """Each terminal segment's capture header — what it would type if `command` is unset."""
    from navig_pipeline.cast import CastError, load as load_cast

    out: dict[int, dict] = {}
    for i, seg in enumerate(scene.get("segments") or []):
        if seg.get("type") == "terminal" and seg.get("cast"):
            try:
                out[i] = load_cast(base / seg["cast"]).header
            except (CastError, OSError, ValueError):
                continue  # a missing cast is the stage's error to report, not the linter's
    return out


def _cast_texts(scene: dict, base: Path) -> list[str]:
    """What each terminal segment's capture printed — the evidence copy is checked against."""
    from navig_pipeline.cast import CastError, load as load_cast

    out: list[str] = []
    for seg in scene.get("segments") or []:
        if seg.get("type") == "terminal" and seg.get("cast"):
            try:
                out.append(load_cast(base / seg["cast"]).output())
            except (CastError, OSError, ValueError):
                continue
    return out


def _print_findings(findings: list, *, title: str) -> None:
    table = ch.create_table(columns=[
        {"name": "level", "no_wrap": True},
        {"name": "where", "no_wrap": True, "style": "cyan"},
        {"name": "rule", "no_wrap": True},
        {"name": "finding"},
    ])
    glyph = {"error": "[red]✗ error[/red]", "warn": "[yellow]▲ warn[/yellow]"}
    for f in findings:
        table.add_row(glyph.get(f.level, f.level), f.where, f.rule, f.message)
    ch.dim(title)
    ch.print_table(table)


@pipeline_app.command("qa")
def pipeline_qa(
    scene: Path = typer.Argument(..., help="A stage scene .json to check before rendering."),
    video: Optional[Path] = typer.Option(None, "--video", "-v", help="Also check a rendered mp4's specs."),
    expect: Optional[float] = typer.Option(None, "--expect", help="Expected video length, seconds."),
    layout: bool = typer.Option(False, "--layout", help="Measure the compiled stage in a headless browser "
                                                         "(caption/panel collisions, TikTok safe zones)."),
    strict: bool = typer.Option(False, "--strict", help="Exit 1 on warnings too, not only errors."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🔎 Catch a video's design bugs before (and after) rendering it.

    Orphaned karaoke words, a caption running into its panel, a capture-only flag typed on
    screen, a render phones would play black — each was a shipped bug once.

        navig pipeline qa scene.json
        navig pipeline qa scene.json --layout --video out/clip.mp4 --expect 24.6
    """
    from navig_pipeline.qa import Finding, check_layout, lint_copy, lint_scene, measure_layout, probe_video
    from navig_pipeline.stage import StageError, build, load_scene

    try:
        data = load_scene(scene)
    except StageError as exc:
        ch.error("Could not read the scene", str(exc))
        raise typer.Exit(2) from exc
    findings: list[Finding] = lint_scene(data, _cast_headers(data, scene.parent))
    posting_file = scene.parent / "posting.json"
    posting = _json.loads(posting_file.read_text(encoding="utf-8")) if posting_file.is_file() else None
    findings += lint_copy(posting, data, _cast_texts(data, scene.parent))
    if layout:
        from navig_browser import cdp_actions

        launched = cdp_actions.new(app="chrome", headless=True, window_size="1080x1920")
        port = launched.get("port")
        if not port:
            ch.error("could not launch a browser to measure with", str(launched.get("error") or ""))
            raise typer.Exit(1)
        try:
            page = build(scene)
            findings += check_layout(asyncio.run(_in_cdp_loop(port, measure_layout(
                page, len(data["segments"]), port=port))))
        except (StageError, RuntimeError) as exc:
            ch.error("Could not measure the stage", str(exc))
            raise typer.Exit(1) from exc
        finally:
            cdp_actions.stop(port=port)
    if video is not None:
        findings += probe_video(video, expect_secs=expect)

    errors = [f for f in findings if f.level == "error"]
    failed = bool(errors) or (strict and bool(findings))
    if as_json:
        ch.raw_print(_json.dumps({"ok": not failed, "findings": [f.as_dict() for f in findings]}, indent=2))
        raise typer.Exit(1 if failed else 0)
    if findings:
        _print_findings(findings, title=f"{scene.name} — {len(errors)} error(s), "
                                        f"{len(findings) - len(errors)} warning(s)")
    if failed:
        ch.error("QA failed", "fix the rows above, then re-run before rendering")
        raise typer.Exit(1)
    checked = "scene" + (" · layout" if layout else "") + (" · video" if video else "")
    ch.success(f"QA clean — {checked}",
               f"next: {CMD} clip clip.md" if video is None else f"next: {CMD} publish {video}")


@pipeline_app.command("publish")
def pipeline_publish(
    clip: Path = typer.Argument(..., help="A finished render (.mp4)."),
    scene: Optional[Path] = typer.Option(None, "--scene", help="Scene the copy is drafted from (default: the "
                                                               "episode's scene*.json next to out/)."),
    index: Optional[Path] = typer.Option(None, "--index", help="Also upsert the entry into this POSTING.md."),
    expect: Optional[float] = typer.Option(None, "--expect", help="Expected length, seconds."),
    youtube: bool = typer.Option(False, "--youtube", help="Also run `social upload --to youtube --dry-run`."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """📦 A render → a ready-to-post pack: spec check, cover, caption, hashtags.

    Nothing is uploaded. TikTok is a human upload (no API); --youtube shows the exact
    Shorts upload as a dry run. Copy comes from the episode's posting.json, else the hook.

        navig pipeline publish out-v2/clip-e07-v2-narrated.mp4 --index ../POSTING.md
    """
    from navig_pipeline.publish import PublishError, build_pack, scene_for_clip
    from navig_pipeline.stage import StageError, load_scene

    here = clip.resolve().parent
    episode = here.parent if here.name.startswith("out") else here
    scene_data = None
    scene_path = scene or scene_for_clip(clip)
    if scene_path is not None:
        try:
            scene_data = load_scene(scene_path)
        except StageError as exc:
            ch.warning(f"scene not usable for copy: {exc}")
    posting = None
    # a localized cut (scene-v2.fr.json) posts its own language's copy (posting.fr.json)
    lang = re.search(r"\.([a-z]{2})\.json$", scene_path.name) if scene_path is not None else None
    for name in ([f"posting.{lang.group(1)}.json"] if lang else []) + ["posting.json"]:
        if (episode / name).is_file():
            posting = _json.loads((episode / name).read_text(encoding="utf-8"))
            break
    try:
        pack = build_pack(clip, scene=scene_data, posting=posting, expect_secs=expect,
                          index=index, youtube=youtube)
    except PublishError as exc:
        ch.error("Could not build the pack", str(exc))
        raise typer.Exit(1) from exc
    if as_json:
        ch.raw_print(_json.dumps(pack.as_dict(), indent=2, ensure_ascii=False))
        raise typer.Exit(1 if pack.blocking else 0)
    table = ch.create_table(columns=[{"name": "", "no_wrap": True, "style": "cyan"}, {"name": "value"}])
    table.add_row("title", pack.title)
    table.add_row("caption", pack.caption)
    table.add_row("hashtags", " ".join(pack.hashtags))
    table.add_row("cover", str(pack.cover))
    table.add_row("entry", str(pack.entry))
    if pack.youtube is not None:
        yt = pack.youtube
        table.add_row("youtube", "[green]● dry-run ok[/green]" if yt.get("ok")
                      else f"[dim]○ {yt.get('skipped') or yt.get('error') or 'failed'}[/dim]")
    ch.print_table(table)
    if pack.findings:
        _print_findings(pack.findings, title="spec check")
    if pack.blocking:
        ch.error("Not ready to post", "the render fails a spec phones enforce — re-render, then publish again")
        raise typer.Exit(1)
    ch.success("Ready to post — upload by hand", f"cover + caption in {pack.entry.name}")


recipe_app = typer.Typer(name="recipe", help="🧾 Episode recipes — a whole cut, portable as one JSON.",
                         no_args_is_help=True)
pipeline_app.add_typer(recipe_app, name="recipe")


@recipe_app.command("export")
def recipe_export(
    episode: Path = typer.Argument(..., help="An episode folder (scene*.json, clip*.md, rebuild.json, casts)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Recipe path (default: <episode>.recipe.json)."),
) -> None:
    """Pack an episode's irreplaceable sources — scenes, shotlists, narration plan, casts.

        navig pipeline recipe export e07-ai-vs-prod
    """
    from navig_pipeline.recipe import RecipeError, export

    try:
        doc = export(episode)
    except RecipeError as exc:
        ch.error("Could not export", str(exc))
        raise typer.Exit(2) from exc
    dst = out or episode.with_name(f"{episode.name}.recipe.json")
    dst.write_text(_json.dumps(doc, indent=1, ensure_ascii=False), encoding="utf-8")
    lacking = [k for k, v in doc["assets"].items() if v.get("missing")]
    ch.success(f"{len(doc['files'])} source file(s) · {len(doc['assets'])} asset(s) listed → {dst}",
               f"{len(lacking)} referenced asset(s) missing on disk: {', '.join(lacking)}" if lacking else None)


@recipe_app.command("apply")
def recipe_apply(
    recipe: Path = typer.Argument(..., help="A .recipe.json from `recipe export`."),
    target: Path = typer.Argument(..., help="Episode folder to write into (created if absent)."),
    force: bool = typer.Option(False, "--force", help="Overwrite files that differ."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be written."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Unpack a recipe into an episode folder — hash-checked, never half-applied.

        navig pipeline recipe apply e07-ai-vs-prod.recipe.json restored/e07
    """
    from navig_pipeline.recipe import RecipeError, apply, load

    try:
        report = apply(load(recipe), target, force=force, dry_run=dry_run)
    except RecipeError as exc:
        ch.error("Could not apply", str(exc))
        raise typer.Exit(2) from exc
    if as_json:
        ch.raw_print(_json.dumps(report, indent=2))
    else:
        labels = (("written", "would write" if dry_run else "wrote"), ("unchanged", "unchanged"),
                  ("conflict", "differs (kept)"), ("refused", "refused (leaves the folder)"),
                  ("missing_assets", "asset not in target"))
        for key, label in labels:
            for name in report[key]:
                ch.dim(f"{label:>27}  {name}")
    if report["conflict"] and not force:
        ch.error(f"{len(report['conflict'])} file(s) differ — nothing written", "re-run with --force to overwrite")
        raise typer.Exit(1)
    if not as_json:
        ch.success(f"{'Would write' if dry_run else 'Applied'} {len(report['written'])} file(s) to {target}",
                   f"copy these assets in before rendering: {', '.join(report['missing_assets'])}"
                   if report["missing_assets"] else None)


@pipeline_app.command("localize")
def pipeline_localize(
    scene: Path = typer.Argument(..., help="A stage scene .json."),
    to: str = typer.Option(..., "--to", "-t", help="Target language code, e.g. fr, es, ja."),
    strings: Optional[Path] = typer.Option(None, "--strings", help="Reviewed {english: localized} JSON — used "
                                                                    "first; the model fills only the gaps."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output (default: <scene>.<lang>.json)."),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing localized scene."),
    narrate: bool = typer.Option(False, "--narrate", help="Also translate the narration plan and voice it in the "
                                                          "target language — captions timed by that voice."),
    allow_spend: bool = typer.Option(False, "--allow-spend", help="With --narrate: allow voicing new lines "
                                                                  "(ElevenLabs bills them; cached lines are free)."),
) -> None:
    """🌍 The same picture in another language — captures untouched.

    Without --narrate: on-screen words only; cues keep their English windows (v1).
    With --narrate: the narration plan is translated, voiced in the target language and
    the cuts re-placed from that voice, into its own voice folder, scene and shotlist —
    then `episode build <ep> --plan rebuild.<lang>.json` renders and packs it.

        navig pipeline localize scene-v2.json --to fr
        navig pipeline localize scene-v2.json --to fr --narrate --allow-spend
    """
    from navig_pipeline.localize import LocalizeError, localize, localize_plan, model_translator
    from navig_pipeline.stage import StageError, load_scene

    lang = to.strip().lower()
    dst = out or scene.with_name(f"{scene.stem}.{lang}.json")
    if dst.exists() and not force:
        ch.error(f"{dst.name} already exists", "pass --force to overwrite, or --out")
        raise typer.Exit(2)
    try:
        data = load_scene(scene)
        supplied = _json.loads(strings.read_text(encoding="utf-8")) if strings else None
        translator = model_translator(context=data.get("title") or scene.stem)
        result, counts = localize(data, lang, translator, strings=supplied)
    except (StageError, LocalizeError, OSError, ValueError) as exc:
        ch.error("Could not localize", str(exc))
        raise typer.Exit(1) from exc
    dst.write_text(_json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    ch.success(f"{dst.name} — {counts['strings']} supplied · {counts['model']} translated",
               None if narrate else f"next: {CMD} qa {dst.name}  (then point a clip at stage:{dst.name})")
    if not narrate:
        return

    from navig_pipeline.episode import EpisodeError, load_plan, narrate as voice, plan_from_legacy

    episode = scene.resolve().parent
    try:
        cfg = load_plan(episode)
        if cfg is None or cfg.get("scene", "scene.json") != scene.name:
            clip_src = next((p.name for p in sorted(episode.glob("clip*.md"))
                             if f"stage:{scene.name}#" in p.read_text(encoding="utf-8")), None)
            if clip_src is None:
                raise EpisodeError(f"no shotlist films {scene.name}")
            cfg = plan_from_legacy(episode, scene=scene.name, clip=clip_src) if cfg is None else \
                {**cfg, "scene": scene.name, "clip": clip_src}
        plan, pcounts = localize_plan(cfg, lang, translator, strings=supplied)
        plan["scene"] = dst.name
        src_clip = (episode / cfg.get("clip", "clip-v2.md")).read_text(encoding="utf-8")
        # its own title → its own render filename (the copy kept the English title, so the
        # French render overwrote nothing on disk but shared a filename with the English one)
        src_clip = re.sub(r"^title: (.*)$", lambda m: f"title: {m.group(1).strip()} {lang}", src_clip,
                          count=1, flags=re.M)
        (episode / plan["clip"]).write_text(src_clip.replace(f"stage:{scene.name}#", f"stage:{dst.name}#"),
                                            encoding="utf-8")
        posting_src = episode / "posting.json"
        if posting_src.is_file():
            src_post = _json.loads(posting_src.read_text(encoding="utf-8"))
            if src_post.get("caption"):
                src_post["caption"] = translator([src_post["caption"]], lang)[0]
            (episode / f"posting.{lang}.json").write_text(
                _json.dumps(src_post, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        plan_path = episode / f"rebuild.{lang}.json"
        plan_path.write_text(_json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
        summary = voice(episode, plan, allow_spend=allow_spend, progress=ch.dim)
    except (EpisodeError, LocalizeError, OSError, ValueError) as exc:
        ch.error("Could not narrate the translation", str(exc))
        raise typer.Exit(1) from exc
    ch.success(f"{plan_path.name} voiced — {summary['lines']} lines, {summary['synthesized']} new, "
               f"cuts {summary['sections']}, speech {summary['separation_lu']} LU over the bed",
               f"next: {CMD} episode build {episode.name} --plan {plan_path.name}")


episode_app = typer.Typer(name="episode", help="🎞️ Episodes — one folder, one command: narrate → check → render → pack.",
                          no_args_is_help=True)
pipeline_app.add_typer(episode_app, name="episode")

_STAGE_GLYPH = {"ran": "[green]● ran[/green]", "skipped": "[dim]○ skipped[/dim]",
                "failed": "[red]✗ failed[/red]", "pending": "[dim]· not run[/dim]"}


@episode_app.command("build")
def episode_build(
    episodes: list[Path] = typer.Argument(..., help="Episode folder(s) — scene*.json + clip*.md (+ rebuild.json)."),
    plan: Optional[Path] = typer.Option(None, "--plan", help="Narration plan to use instead of <episode>/rebuild.json "
                                                             "(e.g. rebuild.fr.json from `localize --narrate`)."),
    allow_spend: bool = typer.Option(False, "--allow-spend", help="Allow paid steps: voicing lines not in the cache, "
                                                                  "generated video shots. Off: refused, named."),
    layout: bool = typer.Option(True, "--layout/--no-layout", help="Measure the stage in a headless browser before rendering."),
    index: Optional[Path] = typer.Option(None, "--index", help="POSTING.md to upsert each pack into "
                                                               "(default: ../POSTING.md when it exists)."),
    youtube: bool = typer.Option(False, "--youtube", help="Also dry-run a YouTube Shorts upload in the pack."),
    keep_going: bool = typer.Option(False, "--keep-going", help="With several episodes, continue past a failed one."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🎬 Build an episode end to end — and stop at the first stage that fails.

    narrate (if a plan exists) → qa scene (+layout) → render → qa video → publish → recipe.
    Nothing is uploaded; nothing paid runs without --allow-spend (cached voice is free).

        navig pipeline episode build e07-ai-vs-prod
        navig pipeline episode build e0*/ --keep-going
    """
    from navig_pipeline.episode import EpisodeError, build

    results: list[dict] = []
    failed = 0
    for ep in episodes:
        ep = ep.resolve()
        if not ep.is_dir():
            ch.error(f"not an episode folder: {ep}")
            raise typer.Exit(2)
        idx = index if index is not None else (ep.parent / "POSTING.md" if (ep.parent / "POSTING.md").is_file() else None)
        if not as_json:
            ch.dim(f"── {ep.name} ──")
        try:
            stages = build(ep, plan=plan, allow_spend=allow_spend, layout=layout, index=idx, youtube=youtube,
                           progress=None if as_json else ch.dim)
        except EpisodeError as exc:
            ch.error(f"{ep.name}: could not start", str(exc))
            raise typer.Exit(2) from exc
        ok = all(s.status != "failed" for s in stages)
        failed += 0 if ok else 1
        results.append({"episode": ep.name, "ok": ok, "stages": [s.as_dict() for s in stages]})
        if not as_json:
            table = ch.create_table(columns=[
                {"name": "stage", "no_wrap": True, "style": "cyan"},
                {"name": "status", "no_wrap": True},
                {"name": "time", "no_wrap": True, "justify": "right"},
                {"name": "detail"},
            ])
            for s in stages:
                table.add_row(s.name, _STAGE_GLYPH.get(s.status, s.status),
                              f"{s.seconds:.1f}s" if s.status != "pending" else "", s.detail)
            ch.print_table(table)
        if not ok and not keep_going:
            break
    if as_json:
        ch.raw_print(_json.dumps({"ok": failed == 0, "episodes": results}, indent=2, ensure_ascii=False))
        raise typer.Exit(1 if failed else 0)
    if failed:
        ch.error(f"{failed} episode(s) stopped at a failed stage", "fix the ✗ row, then build again — "
                 "finished stages are cheap to repeat (voice is cached)")
        raise typer.Exit(1)
    ch.success(f"{len(results)} episode(s) built — ready to post by hand",
               "each pack: cover + caption beside the render; a recipe beside the episode")


@episode_app.command("plan")
def episode_plan(
    episode: Path = typer.Argument(..., help="An episode cut before rebuild.json existed (lines in _vo/build_vo.py)."),
    scene: str = typer.Option("scene-v2.json", "--scene", help="The scene its narrated clip films."),
    clip: str = typer.Option("clip-v2.md", "--clip", help="Its narrated shotlist."),
    bed: str = typer.Option("abyss-bed-40s", "--bed", help="Bed name (videos/_music) or path."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Where to write (default: <episode>/rebuild.json)."),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing plan."),
) -> None:
    """🧭 Reconstruct a narration plan (rebuild.json) from a legacy episode's voice + cuts.

    Each cut becomes "after line X, hold H" — so the same plan places the cuts again from
    any voice, which is what a translated narration needs.
    """
    from navig_pipeline.episode import EpisodeError, plan_from_legacy

    dst = out or episode / "rebuild.json"
    if dst.exists() and not force:
        ch.error(f"{dst.name} already exists", "pass --force to overwrite, or --out")
        raise typer.Exit(2)
    try:
        cfg = plan_from_legacy(episode, scene=scene, clip=clip, bed=bed)
    except (EpisodeError, OSError, ValueError, AttributeError) as exc:
        ch.error("Could not reconstruct the plan", str(exc))
        raise typer.Exit(1) from exc
    dst.write_text(_json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    ch.success(f"{dst.name} — {len(cfg['lines'])} lines · {len(cfg['segs'])} sections",
               f"next: {CMD} localize {scene} --to fr --narrate   (or: {CMD} episode build {episode.name})")


@episode_app.command("draft")
def episode_draft(
    article: Path = typer.Argument(..., help="An article .md, or an article folder (article.md + demo/README.md)."),
    out: Path = typer.Option(..., "--out", "-o", help="New episode folder to write."),
    title: Optional[str] = typer.Option(None, "--title", help="Episode title (default: the article's)."),
    episode_id: str = typer.Option("S01·E??", "--id", help="HUD label, e.g. S01·E08."),
    force: bool = typer.Option(False, "--force", help="Write into an existing folder."),
) -> None:
    """📝 Draft an episode from an article — hook, beats, narration, posting copy.

    Commands are checked against navig's real command manifest (fakes are dropped) and
    numbers against the article (unsourced ones are listed). Nothing is captured: the
    draft says exactly what to record in CAPTURE.md.

        navig pipeline episode draft marketing/launch-2026/articles/02-multi-agent -o e08-five-agents
    """
    from navig_pipeline.draft import DraftError, command_paths, draft, find_manifest, model_ask, write

    src = article / "article.md" if article.is_dir() else article
    if not src.is_file():
        ch.error(f"article not found: {src}")
        raise typer.Exit(2)
    if out.exists() and any(out.iterdir()) and not force:
        ch.error(f"{out} is not empty", "pass --force, or choose a new folder")
        raise typer.Exit(2)
    text = src.read_text(encoding="utf-8")
    demo = src.parent / "demo" / "README.md"
    if demo.is_file():
        text += "\n\nDEMO (verified commands):\n" + demo.read_text(encoding="utf-8")
    manifest = find_manifest()
    if manifest is None:
        ch.warning("command manifest not found — commands will NOT be verified")
    name = title or (re.search(r'^title:\s*"?([^"\n]+)"?', text, re.M) or [None, src.parent.name])[1]
    try:
        d = draft(text, model_ask(), command_paths(manifest) if manifest else None)
        files = write(d, out, title=name, episode_id=episode_id)
    except DraftError as exc:
        ch.error("Could not draft", str(exc))
        raise typer.Exit(1) from exc
    table = ch.create_table(columns=[{"name": "#", "justify": "right"}, {"name": "command", "style": "cyan"},
                                     {"name": "caption"}])
    for i, b in enumerate(d.beats, 1):
        table.add_row(str(i), b["command"], b.get("caption", ""))
    ch.print_table(table)
    for c in d.invalid_commands:
        ch.warning(f"dropped — not a real navig command: {c}")
    for n in d.unsourced_numbers:
        ch.warning(f"number not in the article: {n} — verify before recording")
    ch.success(f"Drafted {out} — {len(files)} files", f"next: record the casts in {out / 'CAPTURE.md'}")
    if d.invalid_commands:
        raise typer.Exit(1)


stats_app = typer.Typer(name="stats", help="📈 Episode numbers — recorded into navig-social's engagement ledger.",
                        no_args_is_help=True)
episode_app.add_typer(stats_app, name="stats")


@stats_app.command("record")
def stats_record(
    episode: Path = typer.Argument(..., help="The episode folder (its name is the post id)."),
    views: Optional[int] = typer.Option(None, "--views"),
    likes: Optional[int] = typer.Option(None, "--likes"),
    comments: Optional[int] = typer.Option(None, "--comments"),
    shares: Optional[int] = typer.Option(None, "--shares"),
    saves: Optional[int] = typer.Option(None, "--saves"),
    avg_watch: Optional[float] = typer.Option(None, "--avg-watch", help="Average watch time, seconds."),
    completion: Optional[float] = typer.Option(None, "--completion", help="Watched full video, percent."),
    follows: Optional[int] = typer.Option(None, "--follows", help="New followers from this video."),
    campaign: Optional[str] = typer.Option(None, "--campaign", help="Default: posting.json `campaign`, else tiktok-s01."),
) -> None:
    """Store a snapshot of a posted episode's numbers (from TikTok's insights screen).

    Re-entering replaces the previous snapshot — never sums. The numbers also show in
    `navig social report`.
    """
    from navig_pipeline.series import SeriesError, record

    values = {"views": views, "likes": likes, "comments": comments, "shares": shares, "saves": saves,
              "avg_watch_ms": round(avg_watch * 1000) if avg_watch is not None else None,
              "completion_pct": round(completion) if completion is not None else None, "follows": follows}
    try:
        used = record(episode.resolve(), values, campaign=campaign)
    except SeriesError as exc:
        ch.error("Could not record", str(exc))
        raise typer.Exit(2) from exc
    n = sum(v is not None for v in values.values())
    ch.success(f"{episode.resolve().name}: {n} metric(s) recorded in {used}",
               f"next: {CMD} episode stats show {episode.resolve().parent}")


@stats_app.command("show")
def stats_show(
    series: Path = typer.Argument(Path("."), help="The series folder (episodes are its children)."),
    campaign: str = typer.Option("tiktok-s01", "--campaign"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Every episode side by side: what the cut is (hook, cuts, pace) and how it did."""
    from navig_pipeline.series import SeriesError, table

    try:
        rows = table(series.resolve(), campaign=campaign)
    except SeriesError as exc:
        ch.error("Could not read the stats", str(exc))
        raise typer.Exit(2) from exc
    if as_json:
        ch.raw_print(_json.dumps(rows, indent=2, ensure_ascii=False))
        return
    cols = [("episode", "episode"), ("narr.", "narration"), ("hook", "hook_s"), ("cuts", "cuts"),
            ("wps", "wps"), ("len", "length_s"), ("views", "views"), ("watch", "watch_ratio"),
            ("done %", "completion_pct"), ("follows/k", "follow_per_k")]
    t = ch.create_table(columns=[{"name": h, "no_wrap": True, **({"style": "cyan"} if k == "episode" else {})}
                                 for h, k in cols])
    for r in rows:
        t.add_row(*[("[dim]—[/dim]" if r.get(k) is None else str(r.get(k))) for _, k in cols])
    ch.print_table(t)
    have = sum(1 for r in rows if r.get("views") is not None)
    ch.dim(f"{have}/{len(rows)} episode(s) have numbers · next: {CMD} episode stats record <episode> --views N "
           "--avg-watch S --completion P")
