"""``navig explore images | pdf | ocr`` — file conversions that never touch the source.

  navig explore images convert shot.heic --to jpg
  navig explore images optimize ./screens
  navig explore pdf merge ./invoices --out invoices.pdf
  navig explore ocr ./screens --lang eng --out screens.txt
"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from navig_explore._typed_path import resolve_user_path
from navig_explore.commands.explore import explore_app
from navig_sdk import console as ch

images_app = typer.Typer(name="images", help="🖼️  Convert or shrink images into new files.", no_args_is_help=True)
pdf_app = typer.Typer(name="pdf", help="📄 Merge, split, compress PDFs; images to PDF.", no_args_is_help=True)
explore_app.add_typer(images_app, name="images")
explore_app.add_typer(pdf_app, name="pdf")


def _existing(target: str) -> Path:
    path = resolve_user_path(target).expanduser()
    if not path.exists():
        ch.error(f"No such file or folder: {path}")
        raise typer.Exit(2)
    return path


def _default_out(source: Path, name: str) -> Path:
    return source / name if source.is_dir() else source.parent / name


def _batch(files: list[Path], work, as_json: bool) -> None:
    """Run *work* per file, report as a table or JSON, exit 1 when any file failed."""
    from navig_explore.images import ImageOpError

    if not files:
        ch.error("No matching files")
        raise typer.Exit(1)
    rows, failed = [], 0
    for path in files:
        try:
            rows.append(work(path))
        except ImageOpError as exc:
            ch.error(str(exc))
            raise typer.Exit(2) from None
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the batch
            failed += 1
            rows.append({"source": str(path), "output": "", "error": f"{type(exc).__name__}: {exc}"[:200]})
    if as_json:
        ch.raw_print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        table = ch.Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("File", no_wrap=True)
        table.add_column("Result")
        for row in rows:
            note = row.get("error") or row.get("skipped") or row.get("output", "")
            extra = "; ".join(row.get("notes") or [])
            table.add_row(Path(row["source"]).name, f"{note}  ({extra})" if extra else note)
        ch.console.print(table)
    if failed:
        raise typer.Exit(1)


@images_app.command("convert")
def images_convert_cmd(
    target: str = typer.Argument(..., help="An image, or a folder of images."),
    to: str = typer.Option("jpg", "--to", help="jpg, png, webp, tiff or bmp."),
    resize: str = typer.Option(None, "--resize", help="Fit inside WIDTHxHEIGHT, or a percentage."),
    quality: int = typer.Option(90, "--quality", min=1, max=100, help="For jpg and webp."),
    strip: bool = typer.Option(False, "--strip-metadata", help="Drop capture date, GPS and camera tags."),
    out: Path = typer.Option(None, "--out", help="Output folder (default: converted/ beside the source)."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Write converted copies; metadata is kept unless --strip-metadata."""
    from navig_explore.images import convert, sources

    path = _existing(target)
    out_dir = resolve_user_path(out) if out else _default_out(path, "converted")
    _batch(sources(path), lambda p: convert(p, out_dir, to=to, resize=resize, quality=quality, strip=strip), as_json)


@images_app.command("optimize")
def images_optimize_cmd(
    target: str = typer.Argument(..., help="A JPEG or PNG, or a folder of them."),
    out: Path = typer.Option(None, "--out", help="Output folder (default: optimized/ beside the source)."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Write smaller copies with identical pixels and metadata."""
    from navig_explore.images import optimize, sources

    path = _existing(target)
    out_dir = resolve_user_path(out) if out else _default_out(path, "optimized")
    _batch(sources(path), lambda p: optimize(p, out_dir), as_json)


@explore_app.command("ocr")
def ocr_cmd(
    target: str = typer.Argument(..., help="An image, or a folder of images."),
    lang: str = typer.Option("eng", "--lang", help="Tesseract language(s), e.g. eng+fra."),
    out: Path = typer.Option(None, "--out", help="Also write all text to this new file."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🔤 Read the text in pictures with the local Tesseract."""
    from navig_explore.images import ImageOpError, ocr, sources

    path = _existing(target)
    out_file = resolve_user_path(out) if out else None
    if out_file and out_file.exists():
        ch.error(f"Already exists: {out_file}")
        raise typer.Exit(2)
    rows, failed = [], 0
    for source in sources(path):
        try:
            rows.append({"source": str(source), "text": ocr(source, lang=lang)})
        except ImageOpError as exc:
            failed += 1
            rows.append({"source": str(source), "text": "", "error": str(exc)})
    if not rows:
        ch.error("No images found")
        raise typer.Exit(1)
    blocks = "\n\n".join(f"### {Path(r['source']).name}\n{r.get('error') or r['text']}" for r in rows)
    if out_file:
        out_file.write_text(blocks + "\n", encoding="utf-8")
    if as_json:
        ch.raw_print(json.dumps(rows, indent=2, ensure_ascii=False))
    elif out_file:
        ch.success(f"Text of {len(rows) - failed} image(s) written", str(out_file))
    else:
        ch.raw_print(blocks)
    if failed:
        raise typer.Exit(1)


def _pdf(action) -> None:
    from navig_explore.images import ImageOpError

    try:
        action()
    except ImageOpError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from None
    except FileExistsError as exc:
        ch.error("Already exists", str(exc.filename))
        raise typer.Exit(2) from None
    except Exception as exc:  # noqa: BLE001 - a damaged or encrypted PDF
        ch.error("PDF operation failed", f"{type(exc).__name__}: {exc}"[:200])
        raise typer.Exit(1) from None


@pdf_app.command("merge")
def pdf_merge_cmd(
    inputs: list[str] = typer.Argument(..., help="PDF files, or folders of PDFs."),
    out: Path = typer.Option(..., "--out", help="New PDF to write."),
) -> None:
    """Join PDFs in natural name order."""
    from navig_explore.images import pdf_merge, sources

    files = [p for target in inputs for p in sources(_existing(target), frozenset({".pdf"}))]
    output = resolve_user_path(out)

    def run() -> None:
        ch.success(f"{pdf_merge(files, output)} page(s) from {len(files)} file(s)", str(output))

    _pdf(run)


@pdf_app.command("split")
def pdf_split_cmd(
    source: str = typer.Argument(..., help="The PDF to split."),
    out: Path = typer.Option(None, "--out", help="Output folder (default: pages/ beside the source)."),
) -> None:
    """One PDF per page."""
    from navig_explore.images import pdf_split

    path = _existing(source)
    out_dir = resolve_user_path(out) if out else path.parent / "pages"
    _pdf(lambda: ch.success(f"{len(pdf_split(path, out_dir))} page file(s)", str(out_dir)))


@pdf_app.command("compress")
def pdf_compress_cmd(
    source: str = typer.Argument(..., help="The PDF to compress."),
    out: Path = typer.Option(None, "--out", help="New PDF (default: <name>.min.pdf)."),
) -> None:
    """Lossless compression into a new file; nothing is written when it would not shrink."""
    from navig_explore.images import pdf_compress

    path = _existing(source)
    output = resolve_user_path(out) if out else path.with_name(f"{path.stem}.min.pdf")

    def run() -> None:
        before, after = pdf_compress(path, output)
        if after < before:
            ch.success(f"{before:,} -> {after:,} bytes", str(output))
        else:
            ch.info("Already as small as it gets; nothing written")

    _pdf(run)


@pdf_app.command("from-images")
def pdf_from_images_cmd(
    target: str = typer.Argument(..., help="Folder of images (or one image)."),
    out: Path = typer.Option(..., "--out", help="New PDF to write."),
) -> None:
    """One page per image, natural name order."""
    from navig_explore.images import images_to_pdf, sources

    files = sources(_existing(target))
    output = resolve_user_path(out)
    _pdf(lambda: ch.success(f"{images_to_pdf(files, output)} page(s)", str(output)))
