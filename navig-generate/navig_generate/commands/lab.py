"""Image Lab commands — the editing and generation verbs on `navig generate …`.

  navig generate restore old.jpg                          4x super-resolution + an honest detail map
  navig generate look-check shots/ --preset image/cinematic [--apply]
  navig generate sizes photo.png --to tiktok --to youtube-thumbnail
  navig generate fix-text sign.png --text "OPEN 24H"
  navig generate stamp cover.png --alt "…" [--describe]   AI-made, in the metadata (labelled as such)
  navig generate remove photo.png --mask m.png --prompt "empty pavement"
  navig generate bg-swap product.png --bg "rainy alley at night" --allow-cloud
  navig generate product-set shot.png --bg "marble counter" --bg "dark studio" --allow-cloud
  navig generate character "Kai in a diner, red jacket" --ref sheet.png --allow-cloud
  navig generate cover track.mp3 [--dry-run] [--allow-cloud]
  navig generate symmetry photo.jpg --effect kaleido --variants 6      mirrors and kaleidoscopes, local

Everything takes files on disk (not store ids); generated results are recorded in the
media store unless --no-ingest is given, so `list` / `keep` / `reject` see them. Local
commands stay local; anything billed says `--allow-cloud`.

Mounted on ``generate_app`` from ``generate.py``.
"""

from __future__ import annotations

import json as _json
from pathlib import Path
from typing import Optional

import typer
from navig_sdk import console as ch

from navig_generate._typed_path import resolve_user_path
from navig_generate.commands.generate import CMD, generate_app

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"}


def _file(p: Path) -> Path:
    src = resolve_user_path(p)
    if not src.is_file():
        ch.error(f"No such file: {src}", "A relative path resolves against the directory you typed it in.")
        raise typer.Exit(2)
    return src


def _out(out: Optional[Path]) -> Optional[Path]:
    return resolve_user_path(out) if out else None


def _err(title: str, exc: Exception, usage: tuple[str, ...] = ("allow cloud", "give", "unknown provider",
                                                               "no face detector", "must be")) -> None:
    ch.error(title, str(exc))
    raise typer.Exit(2 if any(w in str(exc) for w in usage) else 1)


def _need_lab() -> None:
    """Image Lab works on pixels: Pillow + numpy are an extra, not a base dependency.

    A plain ``pip install navig-generate`` has neither, and every verb used to die on a
    ``ModuleNotFoundError`` traceback; say what to install instead.
    """
    import importlib.util  # noqa: PLC0415

    missing = [name for mod, name in (("PIL", "Pillow"), ("numpy", "numpy"))
               if importlib.util.find_spec(mod) is None]
    if missing:
        ch.error(f"Image Lab needs {' and '.join(missing)}",
                 'pip install "navig-generate\\[lab]"')  # \\[ — Rich would eat "[lab]" as a tag
        raise typer.Exit(2)


def _own_output(f: Path, label: str | None) -> bool:
    """True for ``<stem>.<label>.ext`` / ``<stem>.<label>-N.ext`` — a copy this verb wrote earlier."""
    if not label:
        return False
    tail = f.stem.rsplit(".", 1)[-1] if "." in f.stem else ""
    return tail == label or (tail.startswith(f"{label}-") and tail[len(label) + 1:].isdigit())


def _images(paths: list[Path], *, skip_label: str | None = None, extra: tuple[str, ...] = ()) -> list[Path]:
    """Files, and image files inside any folder given — one level deep is plenty for a batch.

    ``skip_label`` leaves out the verb's own earlier outputs found in a folder: a second
    ``look-check imgs/ --apply`` scored last run's ``x.look.png`` copies and wrote
    ``x_look.look.png``. A file named on the command line is always taken.
    ``extra`` adds file types only this verb can read.
    """
    out: list[Path] = []
    for given in paths:
        p = resolve_user_path(given)
        if p.is_dir():
            found = sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in (*IMAGE_EXTS, *extra)
                           and not _own_output(f, skip_label))
            if not found:
                ch.error(f"No images in {p}")
                raise typer.Exit(2)
            out += found
        elif p.is_file():
            out.append(p)
        else:
            ch.error(f"Not found: {p}")
            raise typer.Exit(2)
    return out


def _link(path: str) -> str:
    try:
        return Path(path).resolve().as_uri()
    except Exception:  # noqa: BLE001 - a hyperlink is decoration; the path is the fact
        return ""


def _say_saved(path: str, *extra: str) -> None:
    ch.success(f"Saved {path}")
    for line in extra:
        ch.dim(line)


# ── local ─────────────────────────────────────────────────────────────


@generate_app.command("restore")
def generate_restore(
    file: Path = typer.Argument(..., help="The photo to restore (left untouched)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder (default: beside the file)."),
    max_side: int = typer.Option(900, "--max-side", help="Longest side the local model handles (px)."),
    no_heatmap: bool = typer.Option(False, "--no-heatmap", help="Skip the invented-detail map."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """🔎 4x super-resolution (Real-ESRGAN, local) — with a map of what it invented."""
    _need_lab()
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.restore import restore

    try:
        res = restore(_file(file), out_dir=_out(out), max_side=max_side, heatmap=not no_heatmap)
    except LabError as exc:
        _err("Restore failed", exc, usage=("larger than", "onnxruntime", "pinned hash", "not available"))
    if json_out:
        ch.console.print_json(_json.dumps(res.to_dict()))
        return
    _say_saved(res.output, *res.notes, f"{res.width}×{res.height} · {res.invented_pct}% of it gained detail")
    if res.heatmap:
        ch.dim(f"detail map: {res.heatmap}")


@generate_app.command("look-check")
def generate_look_check(
    paths: list[Path] = typer.Argument(..., help="Image files, or folders of them."),
    palette: Optional[str] = typer.Option(None, "--palette", help="Colours: '#101010,#E23D28'."),
    preset: Optional[str] = typer.Option(None, "--preset", help="An image preset whose palette to use."),
    tolerance: float = typer.Option(12.0, "--tolerance", help="Mean nearest-colour ΔE that still passes."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder (default: beside each file)."),
    apply: bool = typer.Option(False, "--apply", help="Write colour-corrected copies toward the palette."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """🎨 How far each image sits from a wanted palette — and move it closer."""
    _need_lab()
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.look import look_check

    if palette and preset:
        ch.error("give one palette: --palette '#101010,#E23D28' OR --preset <name> — not both")
        raise typer.Exit(2)
    files = _images(paths, skip_label="look")
    cols = [c.strip() for c in palette.split(",")] if palette else None
    try:
        res = look_check(files, palette=cols, preset=preset, tolerance=tolerance, apply=apply,
                         out_dir=_out(out))
    except LabError as exc:
        _err("Look check failed", exc, usage=("give", "no such preset", "strength"))
    if json_out:
        ch.console.print_json(_json.dumps(res.to_dict()))
        if not res.ok:
            raise typer.Exit(1)
        return
    table = ch.create_table(columns=[{"name": "file", "no_wrap": True}, {"name": "ΔE", "justify": "right", "no_wrap": True},
                                     {"name": "", "no_wrap": True}, {"name": "closest palette colour", "no_wrap": True},
                                     {"name": "moved to", "no_wrap": True}])
    for e in res.entries:
        mark = "[green]●[/green]" if e.passed else "[red]✗[/red]"
        moved = f"{e.output}  (ΔE → {e.de_after:.1f})" if e.output and e.de_after is not None else (e.output or "")
        table.add_row(Path(e.path).name, f"{e.de:.1f}", mark, e.nearest[0] if e.nearest else "", moved)
    ch.print_table(table)
    ch.info(f"palette {' '.join(res.palette)} · passes under {res.tolerance:g} ΔE")
    if not apply:
        ch.dim("navig generate look-check … --apply  writes the corrected copies")
    if not res.ok:
        raise typer.Exit(1)


@generate_app.command("sizes")
def generate_sizes(
    file: Path = typer.Argument(..., help="The image (left untouched)."),
    to: list[str] = typer.Option([], "--to", help="Platform size (repeatable). Default: all."),
    pad: bool = typer.Option(False, "--pad", help="Keep the whole picture (bars) instead of cropping."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder (default: beside the file)."),
    no_sheet: bool = typer.Option(False, "--no-sheet", help="Skip the contact sheet of all results."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """📐 Every platform's size, cropped around what the picture is of."""
    _need_lab()
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.sizes import PLATFORM_SIZES, sizes

    try:
        res = sizes(_file(file), targets=to or None, pad=pad, out_dir=_out(out), sheet=not no_sheet)
    except LabError as exc:
        _err("Sizes failed", exc, usage=("unknown platform",))
    if json_out:
        ch.console.print_json(_json.dumps(res.to_dict()))
        return
    table = ch.create_table(columns=[{"name": "size", "no_wrap": True}, {"name": "pixels", "no_wrap": True},
                                     {"name": "centred on", "no_wrap": True}, {"name": "file"}])
    for o in res.outputs:
        table.add_row(o.name, f"{o.width}×{o.height}", o.focus, o.output)
    ch.print_table(table)
    for n in res.notes:
        ch.info(n)
    if res.sheet:
        ch.dim(f"sheet: {res.sheet}")
    ch.dim(f"known sizes: {', '.join(PLATFORM_SIZES)}")


@generate_app.command("fix-text")
def generate_fix_text(
    file: Path = typer.Argument(..., help="The image whose text to fix (left untouched)."),
    text: str = typer.Option(..., "--text", help="What the text should say."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder (default: beside the file)."),
    line: int = typer.Option(0, "--line", help="Which detected text block to replace (0 = largest)."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """🔤 Replace garbled text with the right words, then read it back to check."""
    _need_lab()
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.fixtext import fix_text

    try:
        res = fix_text(_file(file), text, line=line, out_dir=_out(out))
    except LabError as exc:
        _err("Fix-text failed", exc, usage=("give the text", "no readable text", "--line", "OCR"))
    if json_out:
        ch.console.print_json(_json.dumps(res.to_dict()))
        raise typer.Exit(0 if res.expected_seen else 1)
    ch.info(f"before: {res.before or '(nothing read)'}")
    _say_saved(res.output, f"after:  {res.after}")
    for n in res.notes:
        ch.info(n)
    if not res.expected_seen:
        raise typer.Exit(1)


@generate_app.command("stamp")
def generate_stamp(
    files: list[Path] = typer.Argument(..., help="Image files to stamp (modified in place)."),
    alt: Optional[str] = typer.Option(None, "--alt", help="Alt text to store in the file."),
    describe: bool = typer.Option(False, "--describe", help="Write each file's alt text by having the AI look at it (needs an AI)."),
    provider: Optional[str] = typer.Option(None, "--provider", help="Who generated the image (recorded in the comment)."),
    prompt: Optional[str] = typer.Option(None, "--prompt", help="The prompt that made it (goes in as a hash)."),
    note: Optional[str] = typer.Option(None, "--note", help="Your own note instead of the standard comment."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """🏷 Mark files as AI-generated (IPTC DigitalSourceType), with alt text when you give it.

    A label, not a signature: these tags are writable and removable by anyone. Every file is
    re-read after writing — a tag that did not stick is reported as failed, never as done.
    """
    _need_lab()
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.stamp import StampResult, stamp
    from navig_generate.media.lab.stamp import describe as describe_alt

    if describe and alt:
        ch.error("give the alt text OR --describe — not both (--describe writes each file its own)")
        raise typer.Exit(2)
    paths = [_file(f) for f in files]
    try:
        if describe and not alt:
            # Each picture gets ITS OWN description — one file's alt text written into every
            # file of a batch would be wrong on all but the first.
            entries = []
            for path in paths:
                try:
                    with ch.create_spinner(f"Reading {path.name}…"):
                        alt_text = describe_alt(path)
                except LabError as exc:
                    _err(f"Could not describe {path.name}", exc, usage=("no such image", "pass the text"))
                if not json_out:
                    ch.info(f"{path.name}: {alt_text}")
                entries += stamp([path], alt=alt_text, provider=provider, prompt=prompt, note=note).entries
            res = StampResult(entries)
        else:
            res = stamp(paths, alt=alt, provider=provider, prompt=prompt, note=note)
    except LabError as exc:
        _err("Stamp failed", exc)
    if json_out:
        ch.console.print_json(_json.dumps(res.to_dict()))
        raise typer.Exit(0 if res.ok else 1)
    for e in res.entries:  # every file is reported before the exit code says "not all of them"
        if e.ok:
            ch.success(f"Stamped {Path(e.path).name}")
        else:
            ch.error(f"{Path(e.path).name}: not fully stamped", " · ".join(e.failed))
    ch.dim(res.note)
    if not res.ok:
        raise typer.Exit(1)


# ── cloud (billed) ────────────────────────────────────────────────────


@generate_app.command("remove")
def generate_remove(
    file: Path = typer.Argument(..., help="The image (left untouched)."),
    mask: Path = typer.Option(..., "--mask", help="White = the area to remove."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder (default: beside the file)."),
    prompt: str = typer.Option(..., "--prompt", help="What should be there instead."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Calls the image-edit provider (billed)."),
    no_ingest: bool = typer.Option(False, "--no-ingest", help="Do not record the result in the media store."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """✂️ Take an object out — the rest of the picture is proven untouched."""
    _need_lab()
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.remove import remove_object

    try:
        res = remove_object(_file(file), _file(mask), prompt, out_dir=_out(out), allow_cloud=allow_cloud,
                            ingest=not no_ingest)
    except LabError as exc:
        _err("Remove failed", exc)
    if json_out:
        ch.console.print_json(_json.dumps(res.to_dict()))
        raise typer.Exit(0 if res.outside_unchanged else 1)
    _say_saved(res.output, f"untouched area unchanged: {res.outside_unchanged}",
               f"provider had touched {res.raw_changes_outside_pct}% of it before restoring")
    for n in res.notes:
        ch.info(n)
    if res.diff:
        ch.dim(f"what changed: {res.diff}")
    if not res.outside_unchanged:  # the proof failed: the file exists, but it is not a pass
        raise typer.Exit(1)


@generate_app.command("bg-swap")
def generate_bg_swap(
    file: Path = typer.Argument(..., help="The subject's photo (left untouched)."),
    bg: Optional[Path] = typer.Option(None, "--bg", help="A background image file to use."),
    bg_prompt: Optional[str] = typer.Option(None, "--bg-prompt", help="Or a description: 'rainy alley at night'."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder (default: beside the file)."),
    match_light: bool = typer.Option(False, "--match-light", help="Nudge the subject's lightness to the new scene (−6 L* cap)."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Needed for --bg-prompt and for cutting the subject out (Recraft)."),
    no_ingest: bool = typer.Option(False, "--no-ingest", help="Do not record the result in the media store."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """🏞 New background, the subject's own pixels kept in front."""
    _need_lab()
    from navig_generate.media.lab.bgswap import bg_swap
    from navig_generate.media.lab.common import LabError

    try:
        res = bg_swap(_file(file), bg_image=_file(bg) if bg else None, bg_prompt=bg_prompt,
                      match_light=match_light, out_dir=_out(out), allow_cloud=allow_cloud,
                      ingest=not no_ingest)
    except LabError as exc:
        _err("Background swap failed", exc, usage=("allow cloud", "give", "not found"))
    # Without --match-light the subject must be byte-identical; a failed check is not a pass.
    proof_failed = not match_light and not res.subject_identical
    if json_out:
        ch.console.print_json(_json.dumps(res.to_dict()))
        raise typer.Exit(1 if proof_failed else 0)
    _say_saved(res.output, f"background: {res.background}", f"subject matte: {res.matte}")
    if res.matte.startswith("solid"):
        ch.warning("the cut-out came from the local solid-background cutter — check the edge")
    for n in res.notes:
        (ch.warning if n.startswith("Recraft could not") else ch.info)(n)
    if proof_failed:
        raise typer.Exit(1)


@generate_app.command("product-set")
def generate_product_set(
    file: Path = typer.Argument(..., help="The product photo (left untouched)."),
    bg: list[str] = typer.Option(..., "--bg", help="Backdrop description (repeatable): 'marble counter, morning light'."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder (default: beside the file)."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Cut-out + one edit per backdrop (billed)."),
    no_ingest: bool = typer.Option(False, "--no-ingest", help="Do not record results in the media store."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """📦 One product, many backdrops — the product's pixels protected and verified."""
    _need_lab()
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.productset import product_set

    try:
        res = product_set(_file(file), bg, out_dir=_out(out), allow_cloud=allow_cloud, ingest=not no_ingest)
    except LabError as exc:
        _err("Product set failed", exc)
    if json_out:
        ch.console.print_json(_json.dumps(res.to_dict()))
        raise typer.Exit(0 if res.ok else 1)
    table = ch.create_table(columns=[{"name": "backdrop", "no_wrap": True}, {"name": "product pixels", "no_wrap": True},
                                     {"name": "file"}])
    for s in res.shots:
        mark = "[green]● identical[/green]" if s.product_identical else "[red]✗ differs[/red]"
        table.add_row(s.prompt[:48], mark, s.output)
    ch.print_table(table)
    ch.dim(f"cut-out: {res.cutout}")
    for n in res.notes:
        ch.warning(n)
    if not res.ok:  # same verdict as --json: a shot whose product pixels moved is not a pass
        raise typer.Exit(1)


@generate_app.command("character")
def generate_character(
    scene: str = typer.Argument(..., help="The scene: 'Kai in a diner, red jacket'."),
    ref: list[Path] = typer.Option(..., "--ref", help="Reference picture(s) of the character (repeatable)."),
    n: int = typer.Option(1, "--count", "-n", min=1, max=4, help="Images per attempt."),
    tries: int = typer.Option(3, "--tries", min=1, max=10, help="Re-rolls when --min-similarity is set."),
    min_similarity: Optional[float] = typer.Option(None, "--min-similarity", help="Cosine bar; below it re-rolls (no bar = score only)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder (default: beside the reference)."),
    provider: Optional[str] = typer.Option(None, "--provider",
                                           help="kontext (one --ref, the default) | gemini_flash | gemini_pro (several --ref)."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Billed generation + embeddings for scoring."),
    no_ingest: bool = typer.Option(False, "--no-ingest", help="Do not record the result in the media store."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """🧑 Same character, new scene — scored against the reference every time."""
    _need_lab()
    from navig_generate.media.lab.character import character
    from navig_generate.media.lab.common import LabError

    try:
        res = character(scene, [_file(r) for r in ref], n=n, tries=tries, min_similarity=min_similarity,
                        out_dir=_out(out), allow_cloud=allow_cloud, ingest=not no_ingest, provider=provider)
    except LabError as exc:
        _err("Character failed", exc, usage=("give at least one", "give the scene", "reference image not found", "gemini", "kontext takes",
                                             "could not embed", "no image", "navig-explore", "allow cloud"))
    missed = res.met_threshold is False   # a bar was set and no attempt reached it
    if json_out:
        ch.console.print_json(_json.dumps(res.to_dict()))
        if missed:
            raise typer.Exit(1)
        return
    for a in res.attempts:
        if a.accepted:
            mark = "[green]● accepted[/green]"
        elif a.output:
            mark = "[yellow]○ below the bar — kept as the closest[/yellow]"
        else:
            mark = "[dim]○ below the bar — removed[/dim]"
        of = f" (best of {a.candidates})" if a.candidates > 1 else ""
        ch.console.print(f"  attempt {a.index}: {a.similarity:.3f}{of}  {mark}")
    if res.output:
        _say_saved(res.output, *res.notes, f"similarity to the reference: {res.best_similarity:.3f}")
    if res.threshold is None:
        ch.dim("no --min-similarity: the first result was kept and only scored")
    elif missed:
        ch.warning(f"no attempt reached --min-similarity {res.threshold:.3f} — the closest was kept",
                   "raise --tries, add another --ref, or lower the bar")
        raise typer.Exit(1)


@generate_app.command("cover")
def generate_cover(
    track: Path = typer.Argument(..., help="The track the cover is for."),
    extra: str = typer.Option("", "--extra", help="Extra art direction: 'minimal object on dark field'."),
    preset: Optional[str] = typer.Option(None, "--preset", help="An image preset (mood/art direction are used)."),
    count: int = typer.Option(1, "--count", "-n", min=1, max=4),
    provider: Optional[str] = typer.Option(None, "--provider", help="Image provider (default: your configured one)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder (default: beside the track)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the brief built from the music; generate nothing."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Generating images is billed."),
    no_ingest: bool = typer.Option(False, "--no-ingest", help="Do not record results in the media store."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """🖼 Album art derived from the music: its key, tempo and spectrum pick the brief."""
    _need_lab()
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.cover import cover

    try:
        res = cover(_file(track), extra=extra, preset=preset, n=count, out_dir=_out(out), dry_run=dry_run,
                    allow_cloud=allow_cloud, provider=provider, ingest=not no_ingest)
    except LabError as exc:
        _err("Cover failed", exc, usage=("could not analyse", "no such preset", "unknown provider", "1–4", "allow cloud"))
    if json_out:
        ch.console.print_json(_json.dumps(res.to_dict()))
        return
    b = res.brief
    ch.info(f"{b['key']} · {b['bpm']:g} BPM · {', '.join(b['moods'])}")
    ch.dim("palette: " + " ".join(b["palette"]))
    ch.console.print(f"  prompt: {b['prompt']}")
    if res.dry_run:
        ch.success("Dry run — nothing generated")
        return
    for o in res.outputs:
        _say_saved(o, f"link {_link(o)}")
    for n in res.notes:
        ch.warning(n)


def _bg(value: str) -> str:
    """``--bg``: transparent and #hex pass through; anything else is a file the operator typed."""
    if value == "transparent" or value.startswith("#"):
        return value
    return str(resolve_user_path(value))


@generate_app.command("animate")
def generate_animate(
    character: Optional[str] = typer.Argument(None, help="Describe a NEW character (omit with --ref or --frames)."),
    ref: Optional[Path] = typer.Option(None, "--ref", help="A picture of the character to animate (identity is locked to it)."),
    frames: Optional[Path] = typer.Option(None, "--frames", help="Assemble an existing folder of pose frames (free, no provider)."),
    preset: Optional[str] = typer.Option("talk", "--preset", help="A preset (see --list-presets), or none for only your --pose drawings."),
    pose: list[str] = typer.Option([], "--pose", help="Extra or replacement pose: name='what changes' (repeatable)."),
    timeline: Optional[str] = typer.Option(None, "--timeline", help="How poses play: 'neutral:400,open:120,neutral'."),
    ms: int = typer.Option(140, "--ms", help="Milliseconds for a step with no duration."),
    bg: str = typer.Option("transparent", "--bg", help="transparent | #hex colour | a background image file."),
    width: int = typer.Option(480, "--width", help="Output width in pixels (0 = keep the frames' size)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output .gif or .webp (default: beside the source)."),
    provider: str = typer.Option("kontext", "--provider",
                                 help="kontext (FLUX Kontext on Replicate) | gemini_pro | gemini_flash."),
    quality: Optional[str] = typer.Option(
        None, "--quality", help="kontext model: standard (flux-kontext-pro) | max (steadier, 2x the price)."),
    list_presets: bool = typer.Option(False, "--list-presets", help="Show the presets and exit."),
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Show the poses, timeline, billed edits and cost; make nothing."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Each pose is one billed image edit."),
    no_ingest: bool = typer.Option(False, "--no-ingest", help="Do not record the result in the media store."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """🎞 Animated character GIF — the same character in several poses, keyed, aligned and looped."""
    _need_lab()
    from navig_generate.media.lab.animate import PRESETS, animate
    from navig_generate.media.lab.common import LabError

    if list_presets:
        from navig_sdk.console import Table  # noqa: PLC0415

        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Preset", style="bold cyan", no_wrap=True)
        table.add_column("Poses", no_wrap=True)
        table.add_column("Plays")
        for name, p in PRESETS.items():
            table.add_row(name, ", ".join(p["poses"]), p["about"])
        ch.console.print(table)
        ch.dim(f"next: {CMD} animate --ref character.png --preset reporter --dry-run")
        return
    try:
        res = animate(description=character, reference=_file(ref) if ref else None,
                      frames=resolve_user_path(frames) if frames else None, preset=preset, pose_specs=pose,
                      timeline=timeline, ms=ms, bg=_bg(bg),
                      width=width, out=_out(out), provider=provider, dry_run=dry_run,
                      allow_cloud=allow_cloud, ingest=not no_ingest, quality=quality)
    except LabError as exc:
        _err("Animate failed", exc, usage=("give exactly one", "must be", "must end", "no such preset", "--pose",
                                          "timeline", "at least", "at most", "allow cloud", "needs a reference",
                                          "not found", "--frames", "--bg", "--ms", "--quality"))
    if json_out:
        ch.console.print_json(_json.dumps(res.to_dict()))
        return
    steps = " → ".join(f"{n}:{t}" for n, t in res.timeline)
    ch.info(f"poses: {', '.join(res.poses)}")
    ch.dim(f"timeline ({sum(t for _, t in res.timeline) / 1000:.1f} s loop): {steps}")
    if res.dry_run:
        cost = f" (about ${res.est_cost_usd:.2f})" if res.est_cost_usd is not None else ""
        ch.success(f"Dry run — nothing made · {res.billed_edits} billed image edit(s){cost} · "
                   f"frames → {res.frames_dir}")
        return
    w, h = res.size or (0, 0)
    spent = (f" · {res.billed_edits} billed edit(s)"
             + (f", about ${res.est_cost_usd:.2f}" if res.est_cost_usd is not None else "")
             if res.billed_edits else "")
    _say_saved(res.output, f"{w}×{h}{spent} · frames kept in {res.frames_dir} (re-time free with --frames)",
               *res.notes)


@generate_app.command("app-icons")
def media_app_icons(
    spec: Path = typer.Argument(..., help="Icon spec JSON (sources + output; see `navig_generate.media.app_icons`)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="List the files and frames without rendering."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """Build a desktop app's icon set (PNG, ICO, ICNS, tray) from its SVG sources.

    One drawing per job — small frames, the macOS tile and the tray glyph can each
    have their own — rendered by the app's Tauri CLI and packed with Pillow.

      navig generate app-icons apps/echo/src-tauri/icons/source/icons.json
    """
    _need_lab()
    from navig_generate.media import app_icons  # noqa: PLC0415

    spec_path = _file(spec)
    try:
        parsed = app_icons.load_spec(spec_path)
        render = None if dry_run else app_icons.tauri_renderer(app_icons.find_tauri_cli(parsed.root))
        res = app_icons.build(parsed, render, dry_run=dry_run)  # type: ignore[arg-type]
    except app_icons.IconSpecError as exc:
        ch.error("Icon spec unusable", str(exc))
        raise typer.Exit(2)
    except RuntimeError as exc:
        ch.error("Icon set not built", str(exc))
        raise typer.Exit(1)

    if json_out:
        ch.console.print_json(_json.dumps({"dry_run": dry_run, "files": res.written}))
        return
    from rich.table import Table  # noqa: PLC0415

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("File", no_wrap=True)
    table.add_column("Frames", no_wrap=True)
    table.add_column("From")
    for row in res.written:
        table.add_row(row["file"], ", ".join(map(str, row["frames"])), row["source"])
    ch.console.print(table)
    where = parsed.output
    if dry_run:
        ch.info(f"Dry run — nothing written. Run without --dry-run to write {len(res.written)} files to {where}")
    else:
        ch.success(f"{len(res.written)} icon files written to {where}; every ICO and ICNS frame read back")


@generate_app.command("symmetry")
def generate_symmetry(
    paths: Optional[list[Path]] = typer.Argument(None, help="Photos, or folders of them (left untouched)."),
    effect: str = typer.Option("mirror,quad,kaleido", "--effect", "-e",
                               help="Effects, comma-separated, or 'all'. See --list."),
    variants: int = typer.Option(1, "--variants", "-n", help="Pictures per effect, each with other dials."),
    seed: int = typer.Option(1, "--seed", help="Another number gives other variants; the same one repeats them."),
    at: str = typer.Option("0.5,0.5", "--at", help="The point of the photo that becomes the centre: x,y from 0 to 1."),
    angle: float = typer.Option(0.0, "--angle", help="Turn the photo under the mirrors (degrees)."),
    zoom: float = typer.Option(1.0, "--zoom", help="Above 1 looks closer, below 1 takes in more."),
    slide: float = typer.Option(0.0, "--slide", help="Slide the photo under the mirrors, -1 to 1."),
    count: Optional[int] = typer.Option(None, "--count", "-c", help="Segments, tiles, strips, rings or arms."),
    side: str = typer.Option("left", "--side", help="The part mirror and quad keep: left, right, top, bottom, top-left …"),
    size: Optional[int] = typer.Option(None, "--size", help="Longest side of the picture in px (default: up to 2400)."),
    shape: Optional[str] = typer.Option(None, "--shape", help="square, photo, or a ratio like 16:9."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder (default: beside each photo)."),
    png: bool = typer.Option(False, "--png", help="Write PNG instead of JPEG."),
    contact: bool = typer.Option(True, "--sheet/--no-sheet", help="Also write one overview of all the pictures."),
    list_effects: bool = typer.Option(False, "--list", help="Show the effects and stop."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable result."),
) -> None:
    """🪞 Symmetrical pictures from your photos: mirrors, kaleidoscopes, planets, tunnels. Local.

      navig generate symmetry lake.jpg --effect all
      navig generate symmetry lake.jpg -e kaleido -c 12 --at 0.3,0.6 --angle 40
      navig generate symmetry trip/ -e mirror,planet --variants 6 --out worlds/
    """
    _need_lab()
    from navig_generate.media.lab import symmetry as sym
    from navig_generate.media.lab.common import LabError

    if list_effects:
        if json_out:
            ch.console.print_json(_json.dumps([{"id": e.id, "about": e.about, "count": e.count,
                                                "count_min": e.limits[0], "count_max": e.limits[1]}
                                               for e in sym.EFFECTS.values()]))
            return
        table = ch.create_table(columns=[{"name": "effect", "no_wrap": True}, {"name": "what it does"},
                                         {"name": "count", "justify": "right", "no_wrap": True}])
        for e in sym.EFFECTS.values():
            table.add_row(e.id, e.about, f"{e.count} ({e.limits[0]}-{e.limits[1]})" if e.count else "")
        ch.console.print(table)
        return
    if not paths:
        ch.error("give a photo or a folder of photos", f"see the effects with: {CMD} symmetry --list")
        raise typer.Exit(2)

    wanted = [e.strip().lower() for e in effect.split(",") if e.strip()]
    if not wanted or "all" in wanted:
        wanted = list(sym.EFFECTS)
    wanted = list(dict.fromkeys(wanted))
    try:
        x, y = (float(v) for v in at.split(","))
    except ValueError:
        ch.error("--at must be two numbers from 0 to 1, e.g. --at 0.5,0.4")
        raise typer.Exit(2)

    made: list[sym.SymmetryResult] = []
    failed: list[dict[str, str]] = []
    files = [f for f in _images(paths, extra=(".heic", ".heif"))
             if f in {resolve_user_path(p) for p in paths}
             or not any(_own_output(f, label) for label in (*sym.EFFECTS, "symmetry-sheet"))]
    if not files:
        ch.error("only earlier symmetry pictures in that folder: nothing to do")
        raise typer.Exit(2)
    dials = sym.Dials(at=(x, y), angle=angle, zoom=zoom, slide=slide, count=count, side=side.strip().lower())
    for f in files:
        try:
            made += sym.symmetry(f, wanted, dials=dials, variants=variants, seed=seed, size=size, shape=shape,
                                 out_dir=_out(out), png=png)
        except LabError as exc:
            if len(files) == 1:
                _err("Symmetry failed", exc, usage=("give", "must be", "mirror keeps"))
            failed.append({"file": str(f), "why": str(exc)})  # one bad photo does not end a batch
    overview = None
    if contact and len(made) > 1:
        from navig_generate.media.lab.common import out_name

        first = Path(made[0].output)
        overview = sym.sheet(made, out_name(files[0], first.parent, "symmetry-sheet", ".jpg"))
    if json_out:
        ch.console.print_json(_json.dumps({"pictures": [r.to_dict() for r in made], "sheet": overview,
                                           "failed": failed}))
    else:
        for bad in failed:
            ch.warning(f"Skipped {Path(bad['file']).name}", bad["why"])
        if len(made) == 1:
            _say_saved(made[0].output, f"{made[0].width}×{made[0].height}")
        elif made:
            ch.success(f"{len(made)} pictures saved in {Path(made[0].output).parent}")
        if overview:
            ch.dim(f"overview: {overview}")
    if failed:
        raise typer.Exit(1)
