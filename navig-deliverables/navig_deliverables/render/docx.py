"""DOCX emitter — python-docx, no native chart support, so figures are rastered PNGs.

Design constraints that shaped this file:

* **It must open without a repair prompt.** Word's "unreadable content" dialog costs all the
  trust the deliverable was meant to build, so every XML touch (borders, shading, page field)
  writes the minimum the schema allows and nothing else.
* **Hairline, not grid.** NAVIG's aesthetic is hairline frames; a full `Table Grid` reads like
  a 2003 intranet. Tables get a header rule + row separators, nothing else.
* **The footer carries provenance**, including how many figure blocks were uncited. Honesty is
  cheaper than a retraction.
"""

from __future__ import annotations

from pathlib import Path

from navig_deliverables.render._common import (
    BuildResult,
    chart_png,
    fmt_cell,
    is_number,
    provenance_line,
    require,
    sources,
    strict_gate,
    built_at,
)
from navig_deliverables.spec import Block, DeliverableError, ReportSpec
from navig_deliverables.tokens import Tokens

USABLE_WIDTH_IN = 6.45  # A4 (8.27in) less two 0.9in margins, rounded down


# ── low-level XML helpers ──────────────────────────────────────────────────

def _set_bottom_border(paragraph, color: str, size: int = 6, space: int = 4) -> None:
    """A single hairline under a paragraph — used for the title rule and callouts."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    ppr = paragraph._p.get_or_add_pPr()
    borders = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), str(size))
    bottom.set(qn("w:space"), str(space))
    bottom.set(qn("w:color"), color)
    borders.append(bottom)
    ppr.append(borders)


def _set_left_border(paragraph, color: str, size: int = 18, space: int = 12) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    ppr = paragraph._p.get_or_add_pPr()
    borders = OxmlElement("w:pBdr")
    left = OxmlElement("w:left")
    left.set(qn("w:val"), "single")
    left.set(qn("w:sz"), str(size))
    left.set(qn("w:space"), str(space))
    left.set(qn("w:color"), color)
    borders.append(left)
    ppr.append(borders)


def _shade(element, fill: str) -> None:
    """Paragraph or table-cell shading."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    target = element._p.get_or_add_pPr() if hasattr(element, "_p") else element._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    target.append(shd)


def _table_borders(table, color: str) -> None:
    """Header rule + row separators only: the hairline look, not a grid."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tbl_pr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for edge, style in (("top", "single"), ("bottom", "single"), ("insideH", "single"),
                        ("insideV", "nil"), ("left", "nil"), ("right", "nil")):
        element = OxmlElement(f"w:{edge}")
        element.set(qn("w:val"), style)
        if style != "nil":
            element.set(qn("w:sz"), "4")
            element.set(qn("w:space"), "0")
            element.set(qn("w:color"), color)
        borders.append(element)
    tbl_pr.append(borders)


def _repeat_header(row) -> None:
    """Repeat the header row when a table spans pages — a table without headers is unusable."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tr_pr = row._tr.get_or_add_trPr()
    header = OxmlElement("w:tblHeader")
    header.set(qn("w:val"), "true")
    tr_pr.append(header)


def _page_number_field(paragraph) -> None:
    """A real Word PAGE field (not a typed number) so page breaks do not lie."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), " PAGE ")
    run = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "1"
    run.append(text)
    field.append(run)
    paragraph._p.append(field)


# ── styles ─────────────────────────────────────────────────────────────────

def _setup(doc, tokens: Tokens) -> None:
    from docx.shared import Mm, Pt, RGBColor

    section = doc.sections[0]
    section.page_width = Mm(210)
    section.page_height = Mm(297)
    section.top_margin = Mm(tokens.margin("top") * 25.4)
    section.bottom_margin = Mm(tokens.margin("bottom") * 25.4)
    section.left_margin = Mm(tokens.margin("left") * 25.4)
    section.right_margin = Mm(tokens.margin("right") * 25.4)

    normal = doc.styles["Normal"]
    normal.font.name = tokens.font("body")
    normal.font.size = Pt(tokens.size("body"))
    normal.font.color.rgb = RGBColor.from_string(tokens.color("ink"))
    normal.paragraph_format.space_after = Pt(6)
    normal.paragraph_format.line_spacing = 1.12

    for level, (key, before, after) in {
        1: ("h1", 20, 6),
        2: ("h2", 14, 4),
        3: ("h3", 10, 3),
    }.items():
        style = doc.styles[f"Heading {level}"]
        style.font.name = tokens.font("heading")
        style.font.size = Pt(tokens.size(key))
        style.font.bold = True
        style.font.italic = False
        style.font.color.rgb = RGBColor.from_string(tokens.color("ink"))
        style.paragraph_format.space_before = Pt(before)
        style.paragraph_format.space_after = Pt(after)
        style.paragraph_format.keep_with_next = True


# ── block renderers ────────────────────────────────────────────────────────

def _run(paragraph, text: str, tokens: Tokens, *, size: str = "body", color: str = "ink",
         bold: bool = False, italic: bool = False, mono: bool = False):
    from docx.shared import Pt, RGBColor

    run = paragraph.add_run(text)
    run.bold = bold
    run.italic = italic
    run.font.name = tokens.font("mono") if mono else tokens.font("body")
    run.font.size = Pt(tokens.size(size))
    run.font.color.rgb = RGBColor.from_string(tokens.color(color))
    return run


def _caption(doc, text: str, tokens: Tokens) -> None:
    from docx.shared import Pt

    paragraph = doc.add_paragraph()
    paragraph.paragraph_format.space_before = Pt(2)
    paragraph.paragraph_format.space_after = Pt(4)
    _run(paragraph, text, tokens, size="small", color="muted", mono=True)


def _title_block(doc, spec: ReportSpec, tokens: Tokens) -> None:
    from docx.shared import Pt

    title = doc.add_paragraph()
    title.paragraph_format.space_after = Pt(2)
    _run(title, spec.title, tokens, size="title", bold=True, mono=False)

    if spec.subtitle:
        subtitle = doc.add_paragraph()
        subtitle.paragraph_format.space_after = Pt(6)
        _run(subtitle, spec.subtitle, tokens, size="subtitle", color="muted")

    meta = "  ·  ".join(x for x in (spec.author, spec.date) if x)
    if meta:
        line = doc.add_paragraph()
        line.paragraph_format.space_after = Pt(10)
        _run(line, meta, tokens, size="small", color="muted", mono=True)

    rule = doc.add_paragraph()
    rule.paragraph_format.space_after = Pt(10)
    _set_bottom_border(rule, tokens.color("accent"), size=10, space=1)


def _callout(doc, block: Block, tokens: Tokens) -> None:
    from docx.shared import Pt

    fill = {
        "info": tokens.color("accent_soft"),
        "warn": tokens.color("warn_soft"),
        "ok": tokens.color("accent_soft"),
    }.get(block.tone, tokens.color("accent_soft"))
    label_color = {"warn": "warn", "ok": "ok"}.get(block.tone, "accent")

    paragraph = doc.add_paragraph()
    paragraph.paragraph_format.space_before = Pt(6)
    paragraph.paragraph_format.space_after = Pt(8)
    paragraph.paragraph_format.left_indent = Pt(6)
    _shade(paragraph, fill)
    label = {"warn": "WARNING", "ok": "OK", "info": "NOTE"}[block.tone]
    _run(paragraph, f"{label}  ", tokens, size="small", color=label_color, bold=True, mono=True)
    _run(paragraph, block.text, tokens)


def _table(doc, block: Block, tokens: Tokens, locale: str) -> None:
    from docx.shared import Pt, RGBColor
    from docx.enum.table import WD_ALIGN_VERTICAL
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    if block.caption:
        _caption(doc, block.caption, tokens)

    table = doc.add_table(rows=1 + len(block.rows), cols=len(block.columns))
    table.autofit = True
    _table_borders(table, tokens.color("hairline"))

    header = table.rows[0]
    _repeat_header(header)
    for index, name in enumerate(block.columns):
        cell = header.cells[index]
        cell.vertical_alignment = WD_ALIGN_VERTICAL.TOP
        _shade(cell, tokens.color("accent_soft"))
        paragraph = cell.paragraphs[0]
        paragraph.paragraph_format.space_after = Pt(2)
        run = paragraph.add_run(name)
        run.bold = True
        run.font.name = tokens.font("heading")
        run.font.size = Pt(tokens.size("table"))
        run.font.color.rgb = RGBColor.from_string(tokens.color("ink"))

    for r_index, row in enumerate(block.rows, start=1):
        for c_index, value in enumerate(row):
            cell = table.rows[r_index].cells[c_index]
            cell.vertical_alignment = WD_ALIGN_VERTICAL.TOP
            paragraph = cell.paragraphs[0]
            paragraph.paragraph_format.space_after = Pt(2)
            numeric = is_number(value)
            run = paragraph.add_run(fmt_cell(value, locale))
            run.font.name = tokens.font("mono") if numeric else tokens.font("body")
            run.font.size = Pt(tokens.size("table"))
            run.font.color.rgb = RGBColor.from_string(tokens.color("ink"))
            if numeric:
                paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT

    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_after = Pt(2)
    spacer.paragraph_format.line_spacing = 0.6


def _image(doc, block: Block, tokens: Tokens, base: Path) -> None:
    from docx.shared import Inches
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    path = Path(block.path)
    if not path.is_absolute():
        path = (base / path).resolve()
    if not path.is_file():
        raise DeliverableError(f"image not found: {path}")

    width = USABLE_WIDTH_IN
    try:
        from PIL import Image

        with Image.open(path) as img:
            ratio = img.height / img.width if img.width else 0.5
        if ratio > 0.86:  # portrait: cap the height, keep it on one page
            width = min(width, 5.2 / ratio)
    except Exception:  # noqa: BLE001 — Pillow absent or an unreadable header: use the default
        pass

    doc.add_picture(str(path), width=Inches(width))
    doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
    if block.alt:
        _caption(doc, block.alt, tokens)


# ── entry point ────────────────────────────────────────────────────────────

def build(
    spec: ReportSpec,
    out: Path,
    *,
    tokens: Tokens,
    strict: bool = False,
    base: Path | None = None,
) -> BuildResult:
    """Render *spec* to a .docx at *out*. Returns what happened."""
    docx = require("docx", "docx", "A .docx deliverable")
    warnings = strict_gate(spec, strict=strict)
    base = base or Path.cwd()
    doc = docx.Document()

    doc.core_properties.title = spec.title
    doc.core_properties.author = spec.author or "NAVIG"
    doc.core_properties.subject = spec.subtitle
    doc.core_properties.comments = provenance_line(
        spec, tokens, len(spec.unverified()), built_at()
    )

    _setup(doc, tokens)
    _title_block(doc, spec, tokens)

    if spec.unverified():
        _callout(
            doc,
            Block(
                type="callout",
                tone="warn",
                text=(
                    f"{len(spec.unverified())} block(s) in this document carry figures with no "
                    "cited source. Treat those numbers as unverified until they are sourced."
                ),
            ),
            tokens,
        )

    rendered = 0
    first_heading_seen = False

    for block in spec.blocks:
        kind = block.type
        if kind == "heading":
            paragraph = doc.add_heading(level=block.level)
            paragraph.paragraph_format.keep_with_next = True
            if block.level == 1:
                if first_heading_seen:
                    paragraph.paragraph_format.page_break_before = True
                first_heading_seen = True
            _run(
                paragraph,
                block.text,
                tokens,
                size={1: "h1", 2: "h2", 3: "h3"}.get(block.level, "h3"),
                bold=True,
            )
        elif kind == "paragraph":
            paragraph = doc.add_paragraph()
            _run(paragraph, block.text, tokens)
        elif kind in ("bullets", "numbered"):
            style = "List Bullet" if kind == "bullets" else "List Number"
            for item in block.items:
                paragraph = doc.add_paragraph(style=style)
                paragraph.paragraph_format.space_after = _pt(2)
                _run(paragraph, item, tokens)
        elif kind == "table":
            _table(doc, block, tokens, spec.locale)
        elif kind == "chart":
            title = block.title or block.caption or "figure"
            png = chart_png(block, tokens, base / f".navig-chart-{rendered}.png")
            from docx.shared import Inches
            from docx.enum.text import WD_ALIGN_PARAGRAPH

            doc.add_picture(str(png), width=Inches(USABLE_WIDTH_IN))
            doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
            _caption(doc, block.caption or block.title or title, tokens)
            png.unlink(missing_ok=True)
        elif kind == "image":
            _image(doc, block, tokens, base)
        elif kind == "quote":
            from docx.shared import Inches

            paragraph = doc.add_paragraph()
            paragraph.paragraph_format.left_indent = Inches(0.3)
            paragraph.paragraph_format.space_before = _pt(4)
            paragraph.paragraph_format.space_after = _pt(4)
            _set_left_border(paragraph, tokens.color("accent"))
            _run(paragraph, block.text, tokens, size="subtitle", italic=True, color="ink")
            if block.attribution:
                _caption(doc, f"— {block.attribution}", tokens)
        elif kind == "callout":
            _callout(doc, block, tokens)
        elif kind == "page_break":
            doc.add_page_break()
        rendered += 1

    cited = sources(spec.blocks)
    if cited:
        heading = doc.add_heading(level=2)
        _run(heading, "Sources", tokens, size="h2", bold=True)
        for number, label in cited:
            paragraph = doc.add_paragraph()
            paragraph.paragraph_format.space_after = _pt(1)
            _run(paragraph, f"[{number}]  {label}", tokens, size="small", color="muted", mono=True)

    # footer: provenance left, page number right
    from docx.enum.text import WD_TAB_ALIGNMENT
    from docx.shared import Inches

    footer = doc.sections[0].footer.paragraphs[0]
    footer.paragraph_format.tab_stops.add_tab_stop(
        Inches(USABLE_WIDTH_IN), WD_TAB_ALIGNMENT.RIGHT
    )
    _run(
        footer,
        provenance_line(spec, tokens, len(spec.unverified()), built_at()),
        tokens,
        size="footer",
        color="muted",
        mono=True,
    )
    _run(footer, "\t", tokens, size="footer")
    _page_number_field(footer)

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out))

    return BuildResult(
        path=out,
        kind="docx",
        blocks=rendered,
        unverified=len(spec.unverified()),
        warnings=warnings,
        meta={"emitter": "python-docx"},
    )


# tiny geometry helper, kept at the bottom so the block code above reads as layout, not units
def _pt(value: float):
    from docx.shared import Pt

    return Pt(value)
