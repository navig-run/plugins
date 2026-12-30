"""``navig unpack …`` — turn a flat drop folder of PC game archives into per-game extractions.

Typical use:
  navig unpack doctor                       # toolchain
  navig unpack ingest C:\\pc_games_extract  # classify (read-only) → _manifest.json
  navig unpack run   C:\\pc_games_extract   # extract + export every pending game (resumable)
  navig unpack game  C:\\pc_games_extract "Civilization 1"   # one game
  navig unpack report C:\\pc_games_extract  # batch status

Heavy imports stay inside the commands so ``navig help`` stays fast.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Optional

import typer

from navig_mobile.console import Console
from navig_sdk.host import command_name

CMD = command_name("unpack")
c = Console()

unpack_app = typer.Typer(
    name="unpack",
    help="🖥 PC game archives: classify a drop folder, extract every game into per-game "
         "folders, export text/media/audio by language (video excluded by default).",
    no_args_is_help=True,
)

JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable JSON output.")]
VideoOpt = Annotated[bool, typer.Option("--include-video",
                                        help="Keep video files (default: extract everything else)")]
InstallOpt = Annotated[bool, typer.Option("--allow-install",
                                          help="Allow silent installer execution as a last resort "
                                               "(AV scan recommended first)")]


def _show(result, json_out: bool) -> None:
    if json_out:
        typer.echo(json.dumps(result, indent=1, default=str, ensure_ascii=False))
    else:
        c.print_rows(["Key", "Value"], [[k, json.dumps(v, default=str, ensure_ascii=False)[:160]]
                                        for k, v in result.items()])


def _resolve_game(root: Path, query: str) -> Optional[str]:
    """Exact name, unique substring, or None."""
    from navig_mobile.unpack import pc

    games = pc.load_manifest(root).get("games", {})
    if query in games:
        return query
    hits = [n for n in games if query.lower() in n.lower()]
    return hits[0] if len(hits) == 1 else None


def _catch_locked(fn, *args, **kwargs):
    """Run a drop-folder writer; turn a held manifest lock into a clean CLI error."""
    from navig_mobile.unpack import pc

    try:
        return fn(*args, **kwargs)
    except pc.ManifestLockedError as exc:
        c.error(str(exc))
        raise typer.Exit(1) from exc


def _require_manifest(root: Path, pc) -> None:
    if not (root / pc.MANIFEST_NAME).exists():
        c.error(f"{root} was not ingested yet — run `{CMD} ingest {root}` first.")
        raise typer.Exit(2)


@unpack_app.command("doctor")
def cmd_doctor() -> None:
    """Show which external tools and optional Python packages are available."""
    from navig_mobile.unpack import tools

    rows = [[n, p or "MISSING", purpose] for n, p, purpose in tools.status()]
    rows += [[m, "ok" if ok else "MISSING (pip install 'navig-mobile[unpack]')", "python package"]
             for m, ok in tools.python_deps()]
    c.print_rows(["Tool", "Location", "Used for"], rows, title="unpack toolchain")


@unpack_app.command("ingest")
def cmd_ingest(root: Annotated[Path, typer.Argument(help="Drop folder of archives.")],
               json_out: JsonOpt = False) -> None:
    """Classify every archive (volume sets joined, duplicates detected) into _manifest.json."""
    from navig_mobile.unpack import pc

    if not root.is_dir():
        c.error(f"not a folder: {root}")
        raise typer.Exit(2)
    manifest = _catch_locked(pc.ingest, root, log=c.step)
    if json_out:
        _show({n: g["status"] for n, g in sorted(manifest["games"].items())}, True)
    else:
        rows = [[n, g["status"], g["kind"], f"{g['size']:,}"] for n, g in
                sorted(manifest["games"].items())]
        c.print_rows(["Game", "Status", "Kind", "Bytes"], rows, title=str(root))
    c.success(f"manifest: {root / pc.MANIFEST_NAME}")


@unpack_app.command("run")
def cmd_run(root: Annotated[Path, typer.Argument(help="Drop folder (ingested first).")],
            only: Annotated[Optional[str], typer.Option("--only", help="Process one game by name.")] = None,
            retry_failed: Annotated[bool, typer.Option("--retry-failed",
                                                       help="Also retry failed / needs-install games.")] = False,
            include_video: VideoOpt = False,
            allow_install: InstallOpt = False,
            json_out: JsonOpt = False) -> None:
    """Extract and export every pending game, one by one (resumable: re-run skips done games)."""
    from navig_mobile.unpack import pc

    if not (root / pc.MANIFEST_NAME).exists():
        c.error(f"{root} was not ingested yet — run `{CMD} ingest {root}` first.")
        raise typer.Exit(2)
    if only:
        resolved = _resolve_game(root, only)
        if resolved is None:
            c.error(f"no unique game matching {only!r} in the manifest.")
            raise typer.Exit(2)
        only = resolved
    summary = _catch_locked(pc.run_all, root, include_video=include_video,
                            allow_install=allow_install, retry_failed=retry_failed,
                            only=only, log=c.step)
    _show(summary, json_out)
    c.success(f"report: `{CMD} report {root}` · browse: `navig explore {root / '_games'}'")


@unpack_app.command("game")
def cmd_game(root: Annotated[Path, typer.Argument(help="Drop folder.")],
             game: Annotated[str, typer.Argument(help="Game name (unique substring is enough).")],
             include_video: VideoOpt = False,
             allow_install: InstallOpt = False) -> None:
    """Extract and export exactly one game (re-runs it even if done)."""
    from navig_mobile.unpack import pc

    resolved = _resolve_game(root, game)
    if resolved is None:
        c.error(f"no unique game matching {game!r} — see `{CMD} report {root}`.")
        raise typer.Exit(2)
    _catch_locked(pc.run_all, root, include_video=include_video,
                  allow_install=allow_install, only=resolved, log=c.step)
    c.success(f"done: {root / pc.GAMES_DIR / pc.safe_name(resolved)}")


def _build_gallery(root: Path) -> Path:
    """One offline page of every game's screenshot (never walks the 886 GB data/ trees)."""
    from html import escape

    from navig_mobile.unpack import pc

    try:
        from navig_explore.gallery import ExtraSection, build_gallery
    except ImportError as exc:
        c.error("gallery needs the navig-explore plugin — pip install navig-explore")
        raise typer.Exit(3) from exc

    games_root = root / pc.GAMES_DIR
    if not games_root.is_dir():
        c.error(f"{games_root} does not exist — nothing to gallery.")
        raise typer.Exit(2)
    wanted: list[tuple[str, Path]] = []
    for name, rec in sorted(pc.load_manifest(root).get("games", {}).items()):
        if rec.get("status") != "done":
            continue
        d = games_root / pc.safe_name(name)
        if d.is_dir():
            wanted.append((name, d))

    def tiles(ctx) -> list:
        cells, n = [], 0
        for name, d in wanted:
            for ext in (".jpg", ".png", ".webp", ".gif"):
                shot = d / f"screenshot{ext}"
                if not shot.exists():
                    continue
                try:
                    href = ctx.rel_href(shot)
                    thumb = ctx.thumb_href(shot)
                except Exception:  # noqa: BLE001 — a tile must never break the page
                    break
                src = thumb or href
                cells.append(
                    f'<a class="c" href="{escape(href)}"><img src="{escape(src)}" alt="" '
                    f'loading="lazy"><span class="cap">{escape(name)}</span></a>')
                n += 1
                break
        if not cells:
            return []
        return [ExtraSection("games", f"Games ({n})",
                             '<div style="display:grid;grid-template-columns:repeat(auto-fill,'
                             'minmax(200px,1fr));gap:12px">' + "".join(cells) + "</div>",
                             n, None)]

    out = games_root / "gallery.html"
    build_gallery(games_root, out, sections=[], include_root=False,
                  video_root=games_root / "_no_such_video_dir",  # never walk data/ videos
                  extra_sections=tiles, title=f"{root.name} — extracted games", prune=True,
                  footer="navig unpack · outdated list: ../OUTDATED.md")
    return out


def _open_default(path: Path) -> None:
    """Open a file/folder with the OS default (gallery.html → the browser)."""
    import sys

    try:
        if sys.platform == "win32":
            import os

            os.startfile(str(path))  # noqa: S606 — operator's own artifact, explicit path
        else:
            import webbrowser

            webbrowser.open(path.as_uri() if path.is_file() else path.as_uri())
    except Exception as exc:  # noqa: BLE001 — a headless box must not fail the command
        c.info(f"could not open automatically ({exc}) — open manually: {path}")


def _open_explorer(folder: Path) -> None:
    """Open Windows Explorer at the game folders (the screenshots' home)."""
    import sys

    try:
        if sys.platform == "win32":
            import subprocess

            # explorer.exe exits 1 even on success — never treat that as failure
            subprocess.run(["explorer.exe", str(folder)], check=False, timeout=15)
        else:
            _open_default(folder)
    except Exception as exc:  # noqa: BLE001
        c.info(f"could not open Explorer ({exc}) — open manually: {folder}")


@unpack_app.command("report")
def cmd_report(root: Annotated[Path, typer.Argument(help="Drop folder.")],
               json_out: JsonOpt = False,
               gallery: Annotated[bool, typer.Option(
                   "--gallery",
                   help="Also build _games/gallery.html (one tile per game screenshot).")] = False,
               open_gallery: Annotated[bool, typer.Option(
                   "--open",
                   help="Open the screenshot gallery in the default browser (implies --gallery).")] = False,
               explorer: Annotated[bool, typer.Option(
                   "--explorer",
                   help="Open Windows Explorer at _games (implies --gallery).")] = False,
               ) -> None:
    """Batch status: every game, its state, method and languages."""
    from navig_mobile.unpack import pc

    manifest = pc.load_manifest(root)
    games = manifest.get("games", {})
    if gallery or open_gallery or explorer:
        out = _build_gallery(root)
        c.success(f"gallery: {out}")
        if open_gallery:
            _open_default(out)
        if explorer:
            _open_explorer(root / pc.GAMES_DIR)
    if json_out:
        _show({n: {k: g.get(k) for k in ("status", "method", "size", "error")} for n, g in
               sorted(games.items())}, True)
        return
    counts: dict[str, int] = {}
    for g in games.values():
        counts[g["status"]] = counts.get(g["status"], 0) + 1
    rows = [[n, g["status"], g.get("method", ""), f"{g['size']:,}",
             (g.get("error") or "")[:60]] for n, g in sorted(games.items())]
    c.print_rows(["Game", "Status", "Method", "Bytes", "Error"], rows, title=str(root))
    c.info(" · ".join(f"{v} {k}" for k, v in sorted(counts.items()))
           + f" · updated {manifest.get('updated', '-')}")
    failed = [n for n, g in games.items() if g["status"] in ("failed", "needs-install")]
    if failed:
        c.error(f"{len(failed)} not extracted: " + ", ".join(sorted(failed)))
        raise typer.Exit(1)


@unpack_app.command("screenshot")
def cmd_screenshot(root: Annotated[Path, typer.Argument(help="Drop folder.")],
                   only: Annotated[Optional[str], typer.Option("--only",
                                                               help="Only games matching this.")] = None,
                   force: Annotated[bool, typer.Option("--force",
                                                       help="Re-fetch even when a screenshot exists.")] = False,
                   max_workers: Annotated[int, typer.Option("--max-workers")] = 4,
                   json_out: JsonOpt = False) -> None:
    """Fetch a screenshot per done game (Steam first, Wikidata fallback) into each folder."""
    from navig_mobile.unpack import catalog, pc

    _require_manifest(root, pc)
    counts = _catch_locked(catalog.fetch_all_screenshots, root, only=only, force=force,
                           max_workers=max_workers, log=c.step)
    _show(counts, json_out)
    c.success(f"{counts.get('fetched', 0) + counts.get('existing', 0)} of "
              f"{counts.get('games', 0)} games have a screenshot")


@unpack_app.command("versions")
def cmd_versions(root: Annotated[Path, typer.Argument(help="Drop folder.")],
                 probe: Annotated[bool, typer.Option(
                     "--probe", help="Keyless web search for games without research JSON.")] = False,
                 refresh: Annotated[bool, typer.Option(
                     "--refresh", help="Ignore the 7-day search cache.")] = False,
                 json_out: JsonOpt = False) -> None:
    """Merge research + local versions → _catalog/catalog.json and the OUTDATED.md list."""
    from navig_mobile.unpack import catalog, pc

    _require_manifest(root, pc)
    summary = _catch_locked(catalog.build_catalog, root, probe=probe, refresh=refresh,
                            log=c.step)
    _show(summary, json_out)
    c.success(f"outdated list: {root / 'OUTDATED.md'}")


@unpack_app.command("pak")
def cmd_pak(root: Annotated[Path, typer.Argument(help="Drop folder.")],
            only: Annotated[Optional[str], typer.Option("--only",
                                                        help="Only games matching this.")] = None,
            all_files: Annotated[bool, typer.Option(
                "--all", help="No per-pak loose-file cap.")] = False,
            force: Annotated[bool, typer.Option(
                "--force", help="Redo paks already marked done.")] = False,
            json_out: JsonOpt = False) -> None:
    """Extract loose files (loc/config/json/text/images/audio) from Unreal .pak archives."""
    from navig_mobile.unpack import pak, pc

    _require_manifest(root, pc)
    manifest = pc.load_manifest(root)
    totals: dict = {"paks": 0, "extracted": 0, "failed": 0, "encrypted": 0, "games": 0,
                    "errors": 0}
    cap = 1_000_000 if all_files else pak.PER_PAK_CAP

    def per_game(game_dir: Path) -> None:
        res = pak.pak_pass(game_dir, log=c.step, cap=cap, force=force)
        for k in ("paks", "extracted", "failed", "encrypted"):
            totals[k] += res.get(k, 0)

    try:
        for name, rec in sorted(manifest.get("games", {}).items()):
            if rec.get("status") != "done" or (only and only.lower() not in name.lower()):
                continue
            game_dir = root / pc.GAMES_DIR / pc.safe_name(name)
            if not game_dir.is_dir():
                continue
            totals["games"] += 1
            try:
                _catch_locked(per_game, game_dir)
            except SystemExit:
                raise
            except Exception as exc:  # noqa: BLE001 — one bad game never stops the pak pass
                totals["errors"] += 1
                c.info(f"{name}: pak pass failed — {type(exc).__name__}: {exc}")
    except FileNotFoundError as exc:
        c.error(str(exc))
        raise typer.Exit(3) from exc
    _show(totals, json_out)
    c.success(f"pak: {totals['extracted']} loose files from {totals['paks']} paks "
              f"across {totals['games']} games")


@unpack_app.command("ue")
def cmd_ue(root: Annotated[Path, typer.Argument(help="Drop folder.")],
           only: Annotated[Optional[str], typer.Option("--only",
                                                       help="Only games matching this.")] = None,
           no_textures: Annotated[bool, typer.Option(
               "--no-textures", help="Skip the umodel texture/sound pass.")] = False,
           no_audio: Annotated[bool, typer.Option(
               "--no-audio", help="Skip the Wwise audio pass.")] = False,
           force: Annotated[bool, typer.Option(
               "--force", help="Ignore the resume state and redo every folder.")] = False,
           json_out: JsonOpt = False) -> None:
    """Convert cooked Unreal Engine 4 assets in .pak files: textures → png, Wwise → ogg."""
    from navig_mobile.unpack import pc, ueassets

    _require_manifest(root, pc)
    manifest = pc.load_manifest(root)
    totals: dict = {"games": 0, "png": 0, "sounds": 0, "ogg": 0, "encrypted": 0,
                    "failed": 0, "errors": 0}

    def per_game(game_dir: Path) -> None:
        res = ueassets.ue_pass(game_dir, log=c.step, textures=not no_textures,
                               audio=not no_audio, force=force)
        if res.get("pak_dirs") or res.get("encrypted"):
            totals["games"] += 1
        for k in ("png", "sounds", "ogg", "encrypted", "failed"):
            totals[k] += res.get(k, 0)

    try:
        for name, rec in sorted(manifest.get("games", {}).items()):
            if rec.get("status") != "done" or (only and only.lower() not in name.lower()):
                continue
            game_dir = root / pc.GAMES_DIR / pc.safe_name(name)
            if not game_dir.is_dir():
                continue
            try:
                _catch_locked(per_game, game_dir)
            except SystemExit:
                raise
            except FileNotFoundError:
                raise
            except Exception as exc:  # noqa: BLE001 — one bad game never stops the pass
                totals["errors"] += 1
                c.info(f"{name}: ue pass failed — {type(exc).__name__}: {exc}")
    except FileNotFoundError as exc:
        c.error(str(exc))
        raise typer.Exit(3) from exc
    _show(totals, json_out)
    c.success(f"ue: {totals['png']} images, {totals['sounds']} sounds, "
              f"{totals['ogg']} Wwise ogg across {totals['games']} games")
    if totals["errors"] or totals["failed"]:
        raise typer.Exit(1)


@unpack_app.command("relang")
def cmd_relang(root: Annotated[Path, typer.Argument(help="Drop folder.")],
               json_out: JsonOpt = False) -> None:
    """Re-file every extract/loc/und/ file whose content sniffing proves its language."""
    from navig_mobile.unpack import localization, pc

    _require_manifest(root, pc)
    manifest = pc.load_manifest(root)
    totals = {"moved": 0, "games": 0}
    for name, rec in sorted(manifest.get("games", {}).items()):
        if rec.get("status") != "done":
            continue
        game_dir = root / pc.GAMES_DIR / pc.safe_name(name)
        if not game_dir.is_dir():
            continue
        res = _catch_locked(localization.refile_und, game_dir, log=c.step)
        totals["moved"] += res.get("moved", 0)
        totals["games"] += 1
    _show(totals, json_out)
    c.success(f"refiled {totals['moved']} file(s) across {totals['games']} games")
