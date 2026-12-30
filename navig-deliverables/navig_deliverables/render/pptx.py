"""PPTX emitter — python-pptx, 16:9, native charts, evidence in speaker notes.

Why this file is bigger than the DOCX one: a slide has to decide **when to break**. There is no
reflow, so the emitter estimates heights and starts a continuation slide before content falls off
the bottom. The estimate is deliberately simple (characters → lines → inches) because a
deterministic pagination is testable; a "looks fine on my machine" layout is not.

Native charts, not images: python-pptx can carry real chart XML, so a deck is editable by the
person who receives it. The DOCX emitter has no such option and rasters instead.

Speaker notes carry the citations for the blocks on that slide — a reviewer can check a figure
without leaving the slide they are on.
"""

from __future__ import annotations

import math
from pathlib import Path

from navig_deliverables.render._common import (
    BuildResult,
    fmt_cell,
    is_number,
    require,
    sources,
    strict_gate,
)
from navig_deliverables.spec import Block, DeliverableError, ReportSpec
from navig_deliverables.tokens import Tokens

SLIDE_W = 13.333
SLIDE_H = 7.5
MARGIN = 0.72
CONTENT_W = SLIDE_W - 2 * MARGIN
BOTTOM = 6.55
FOOTER_Y = 6.95

#: Slide type is bigger than print type by design — the token scale is calibrated for A4.
SIZE = {
    "title": 40,
    "subtitle": 19,
    "h1": 30,
    "h2": 19,
    "h3": 16,
    "body": 16,
    "table": 11,
    "small": 12,
    "footer": 9,
    "quote": 22,
}


class _Deck:
    """Slide cursor: current slide, vertical position, what still needs breaking."""

    def __init__(self, prs, tokens: Tokens, spec: ReportSpec):  # noqa: ANN001 - python-pptx types
        self.prs = prs
        self.tokens = tokens
        self.spec = spec
        self.slide = None
        self.y = 0.0
        self.title = ""
        self.notes: list[str] = []
        self.slides = 0

    # ── slide lifecycle ─────────────────────────────────────────────────────
    def cover(self) -> None:
        from pptx.util import Inches, Pt
        from pptx.dml.color import RGBColor
        from pptx.enum.shapes import MSO_SHAPE

        slide = self.prs.slides.add_slide(self.prs.slide_layouts[6])
        self.slides += 1

        band = slide.shapes.add_shape(
            MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), Inches(0.22), Inches(SLIDE_H)
        )
        band.fill.solid()
        band.fill.fore_color.rgb = RGBColor.from_string(self.tokens.color("accent"))
        band.line.fill.background()

        title = slide.shapes.add_textbox(
            Inches(MARGIN + 0.25), Inches(2.25), Inches(CONTENT_W - 0.25), Inches(2.0)
        )
        tf = title.text_frame
        tf.word_wrap = True
        tf.margin_left = tf.margin_right = 0
        paragraph = tf.paragraphs[0]
        run = paragraph.add_run()
        run.text = self.spec.title
        run.font.size = Pt(SIZE["title"])
        run.font.bold = True
        run.font.name = self.tokens.font("heading")
        run.font.color.rgb = RGBColor.from_string(self.tokens.color("ink"))

        if self.spec.subtitle:
            sub = slide.shapes.add_textbox(
                Inches(MARGIN + 0.25), Inches(4.05), Inches(CONTENT_W - 1.2), Inches(0.9)
            )
            stf = sub.text_frame
            stf.word_wrap = True
            stf.margin_left = stf.margin_right = 0
            srun = stf.paragraphs[0].add_run()
            srun.text = self.spec.subtitle
            srun.font.size = Pt(SIZE["subtitle"])
            srun.font.name = self.tokens.font("body")
            srun.font.color.rgb = RGBColor.from_string(self.tokens.color("muted"))

        meta = "   ·   ".join(x for x in (self.spec.author, self.spec.date) if x)
        if meta:
            line = slide.shapes.add_textbox(
                Inches(MARGIN + 0.25), Inches(5.25), Inches(CONTENT_W - 1.2), Inches(0.4)
            )
            ltf = line.text_frame
            ltf.margin_left = ltf.margin_right = 0
            lrun = ltf.paragraphs[0].add_run()
            lrun.text = meta
            lrun.font.size = Pt(SIZE["small"])
            lrun.font.name = self.tokens.font("mono")
            lrun.font.color.rgb = RGBColor.from_string(self.tokens.color("muted"))

        self._footer(slide)

    def next_slide(self, title: str) -> None:
        from pptx.util import Inches, Pt
        from pptx.dml.color import RGBColor
        from pptx.enum.shapes import MSO_SHAPE

        slide = self.prs.slides.add_slide(self.prs.slide_layouts[6])
        self.slides += 1
        # flush BEFORE the new slide becomes current, or the notes land on the wrong slide
        self._flush_notes()
        self.slide = slide
        self.title = title
        self.y = 1.55

        if title:
            box = slide.shapes.add_textbox(
                Inches(MARGIN), Inches(0.52), Inches(CONTENT_W), Inches(0.8)
            )
            tf = box.text_frame
            tf.word_wrap = True
            tf.margin_left = tf.margin_right = 0
            run = tf.paragraphs[0].add_run()
            run.text = title
            run.font.size = Pt(SIZE["h1"])
            run.font.bold = True
            run.font.name = self.tokens.font("heading")
            run.font.color.rgb = RGBColor.from_string(self.tokens.color("ink"))

            rule = slide.shapes.add_shape(
                MSO_SHAPE.RECTANGLE,
                Inches(MARGIN),
                Inches(1.34),
                Inches(CONTENT_W),
                Inches(0.02),
            )
            rule.fill.solid()
            rule.fill.fore_color.rgb = RGBColor.from_string(self.tokens.color("hairline"))
            rule.line.fill.background()

        self._footer(slide)

    def need(self, height: float) -> None:
        """Start a continuation slide when *height* no longer fits."""
        if self.y + height > BOTTOM:
            self.next_slide(f"{self.title} (cont.)" if self.title else "")

    def _footer(self, slide) -> None:  # noqa: ANN001
        from pptx.util import Inches, Pt
        from pptx.dml.color import RGBColor

        box = slide.shapes.add_textbox(
            Inches(MARGIN), Inches(FOOTER_Y), Inches(CONTENT_W - 1.0), Inches(0.3)
        )
        tf = box.text_frame
        tf.margin_left = tf.margin_right = 0
        run = tf.paragraphs[0].add_run()
        run.text = f"{self.tokens.footer or 'Built by NAVIG'}   ·   template {self.tokens.id}"
        run.font.size = Pt(SIZE["footer"])
        run.font.name = self.tokens.font("mono")
        run.font.color.rgb = RGBColor.from_string(self.tokens.color("muted"))

        number = slide.shapes.add_textbox(
            Inches(SLIDE_W - MARGIN - 0.8), Inches(FOOTER_Y), Inches(0.8), Inches(0.3)
        )
        ntf = number.text_frame
        ntf.margin_left = ntf.margin_right = 0
        nrun = ntf.paragraphs[0].add_run()
        nrun.text = str(self.slides)
        nrun.font.size = Pt(SIZE["footer"])
        nrun.font.name = self.tokens.font("mono")
        nrun.font.color.rgb = RGBColor.from_string(self.tokens.color("muted"))
        from pptx.enum.text import PP_ALIGN

        ntf.paragraphs[0].alignment = PP_ALIGN.RIGHT

    def _flush_notes(self) -> None:
        if self.slide is not None and self.notes:
            self.slide.notes_slide.notes_text_frame.text = "\n".join(self.notes)
            self.notes = []

    def note(self, block: Block) -> None:
        for item in block.evidence:
            self.notes.append(f"block: {item.label()}")

    # ── text ────────────────────────────────────────────────────────────────
    def text(self, value: str, *, size: int, color: str = "ink", bold: bool = False,
             italic: bool = False, mono: bool = False, left: float = MARGIN,
             width: float = CONTENT_W, space_after: float = 0.10) -> float:
        from pptx.util import Inches, Pt
        from pptx.dml.color import RGBColor

        height = text_height(value, width, size) + space_after
        self.need(height)
        box = self.slide.shapes.add_textbox(
            Inches(left), Inches(self.y), Inches(width), Inches(height)
        )
        tf = box.text_frame
        tf.word_wrap = True
        tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
        run = tf.paragraphs[0].add_run()
        run.text = value
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.italic = italic
        run.font.name = self.tokens.font("mono") if mono else self.tokens.font("body")
        run.font.color.rgb = RGBColor.from_string(self.tokens.color(color))
        self.y += height
        return height


def text_height(value: str, width_in: float, pts: int) -> float:
    """Estimate the rendered height of wrapped text, in inches.

    Calibrated as characters-per-line ≈ width_in / (pts × 0.0075) for a humanist sans, then
    lines × line-height. It over-estimates slightly, which is the safe direction: a slide with a
    little air reads better than one clipping its last bullet.
    """
    per_line = max(int(width_in / (pts * 0.0075)), 12)
    lines = sum(max(1, math.ceil(len(part) / per_line)) for part in value.split("\n"))
    return lines * pts * 1.28 / 72


# ── block renderers ────────────────────────────────────────────────────────

def _heading(deck: _Deck, block: Block) -> None:
    if block.level == 1:
        deck.next_slide(block.text)
    elif block.level == 2:
        deck.need(0.8)
        deck.y += 0.06
        deck.text(block.text, size=SIZE["h2"], bold=True)
    else:
        deck.text(block.text, size=SIZE["h3"], bold=True, color="muted")


def _bullets(deck: _Deck, block: Block, numbered: bool) -> None:
    for index, item in enumerate(block.items, start=1):
        marker = f"{index}.  " if numbered else "•  "
        deck.text(f"{marker}{item}", size=SIZE["body"], left=MARGIN + 0.18,
                  width=CONTENT_W - 0.18, space_after=0.04)


def _table(deck: _Deck, block: Block, locale: str) -> None:
    from pptx.util import Inches, Pt
    from pptx.dml.color import RGBColor
    from pptx.enum.text import PP_ALIGN

    rows, cols = len(block.rows) + 1, len(block.columns)
    row_h = 0.34
    height = rows * row_h + 0.12
    deck.need(height + 0.2)

    if block.caption:
        deck.text(block.caption, size=SIZE["small"], color="muted", mono=True)

    shape = deck.slide.shapes.add_table(
        rows, cols, Inches(MARGIN), Inches(deck.y), Inches(CONTENT_W), Inches(height)
    )
    table = shape.table
    col_w = CONTENT_W / cols
    for c in range(cols):
        table.columns[c].width = Inches(col_w)
    for r in range(rows):
        table.rows[r].height = Inches(row_h)

    for c, name in enumerate(block.columns):
        cell = table.cell(0, c)
        cell.text = ""
        cell.fill.solid()
        cell.fill.fore_color.rgb = RGBColor.from_string(deck.tokens.color("accent_soft"))
        cell.margin_left = cell.margin_right = Inches(0.06)
        run = cell.text_frame.paragraphs[0].add_run()
        run.text = name
        run.font.bold = True
        run.font.size = Pt(SIZE["table"])
        run.font.color.rgb = RGBColor.from_string(deck.tokens.color("ink"))

    for r, row in enumerate(block.rows, start=1):
        for c, value in enumerate(row):
            cell = table.cell(r, c)
            cell.text = ""
            cell.margin_left = cell.margin_right = Inches(0.06)
            run = cell.text_frame.paragraphs[0].add_run()
            run.text = fmt_cell(value, locale)
            run.font.size = Pt(SIZE["table"])
            run.font.name = deck.tokens.font("mono") if is_number(value) else deck.tokens.font("body")
            run.font.color.rgb = RGBColor.from_string(deck.tokens.color("ink"))
            if is_number(value):
                cell.text_frame.paragraphs[0].alignment = PP_ALIGN.RIGHT

    deck.y += height + 0.14


def _chart(deck: _Deck, block: Block) -> None:
    from pptx.util import Inches, Pt
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION

    chart_kind = {
        "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
        "bar": XL_CHART_TYPE.BAR_CLUSTERED,
        "line": XL_CHART_TYPE.LINE_MARKERS,
    }[block.kind]

    height = 4.15
    deck.need(height + 0.2)

    data = CategoryChartData()
    data.categories = block.labels
    for series in block.series:
        data.add_series(str(series.get("name") or "series"), [float(v) for v in series["values"]])

    frame = deck.slide.shapes.add_chart(
        chart_kind, Inches(MARGIN), Inches(deck.y), Inches(CONTENT_W), Inches(height), data
    )
    chart = frame.chart
    chart.font.size = Pt(SIZE["table"])
    chart.font.name = deck.tokens.font("body")
    chart.has_legend = len(block.series) > 1
    if chart.has_legend:
        chart.legend.position = XL_LEGEND_POSITION.BOTTOM
        chart.legend.include_in_layout = False
    if block.title:
        chart.has_title = True
        chart.chart_title.text_frame.text = block.title
        chart.chart_title.text_frame.paragraphs[0].runs[0].font.size = Pt(SIZE["h3"])
    plot = chart.plots[0]
    plot.has_data_labels = True
    plot.data_labels.font.size = Pt(SIZE["small"] - 1)
    if block.kind in ("column", "bar"):
        plot.gap_width = 70

    deck.y += height + 0.12
    if block.caption:
        deck.text(block.caption, size=SIZE["small"], color="muted", mono=True)


def _image(deck: _Deck, block: Block, base: Path) -> None:
    from pptx.util import Inches

    path = Path(block.path)
    if not path.is_absolute():
        path = (base / path).resolve()
    if not path.is_file():
        raise DeliverableError(f"image not found: {path}")

    width, height = 6.2, 3.8
    try:
        from PIL import Image

        with Image.open(path) as img:
            ratio = img.height / img.width if img.width else 0.6
        width = min(CONTENT_W, 9.6)
        height = width * ratio
        if height > 4.3:
            height = 4.3
            width = height / ratio
    except Exception:  # noqa: BLE001 - Pillow absent: assume 16:10
        pass

    deck.need(height + 0.2)
    deck.slide.shapes.add_picture(
        str(path), Inches(MARGIN), Inches(deck.y), Inches(width), Inches(height)
    )
    deck.y += height + 0.12
    if block.alt:
        deck.text(block.alt, size=SIZE["small"], color="muted", mono=True)


def _quote(deck: _Deck, block: Block) -> None:
    from pptx.util import Inches
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE

    height = text_height(block.text, CONTENT_W - 0.6, SIZE["quote"]) + 0.5
    deck.need(height)

    bar = deck.slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, Inches(MARGIN), Inches(deck.y), Inches(0.06), Inches(height - 0.2)
    )
    bar.fill.solid()
    bar.fill.fore_color.rgb = RGBColor.from_string(deck.tokens.color("accent"))
    bar.line.fill.background()

    deck.text(block.text, size=SIZE["quote"], italic=True, left=MARGIN + 0.3,
              width=CONTENT_W - 0.6, space_after=0.05)
    if block.attribution:
        deck.text(f"— {block.attribution}", size=SIZE["small"], color="muted", mono=True)


def _callout(deck: _Deck, block: Block) -> None:
    from pptx.util import Inches, Pt
    from pptx.dml.color import RGBColor

    width = CONTENT_W - 0.1
    height = text_height(block.text, width - 0.4, SIZE["body"]) + 0.45
    deck.need(height + 0.1)

    fill = {
        "warn": deck.tokens.color("warn_soft"),
        "ok": deck.tokens.color("accent_soft"),
        "info": deck.tokens.color("accent_soft"),
    }[block.tone]
    box = deck.slide.shapes.add_textbox(
        Inches(MARGIN), Inches(deck.y), Inches(width), Inches(height)
    )
    box.fill.solid()
    box.fill.fore_color.rgb = RGBColor.from_string(fill)
    box.line.fill.background()
    tf = box.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = Inches(0.18)
    tf.margin_top = tf.margin_bottom = Inches(0.12)
    label = {"warn": "WARNING", "ok": "OK", "info": "NOTE"}[block.tone]
    run = tf.paragraphs[0].add_run()
    run.text = f"{label}   "
    run.font.bold = True
    run.font.size = Pt(SIZE["small"])
    run.font.name = deck.tokens.font("mono")
    run.font.color.rgb = RGBColor.from_string(
        deck.tokens.color("warn" if block.tone == "warn" else "accent")
    )
    body = tf.paragraphs[0].add_run()
    body.text = block.text
    body.font.size = Pt(SIZE["body"])
    body.font.name = deck.tokens.font("body")
    body.font.color.rgb = RGBColor.from_string(deck.tokens.color("ink"))
    deck.y += height + 0.14


# ── entry point ────────────────────────────────────────────────────────────

def build(
    spec: ReportSpec,
    out: Path,
    *,
    tokens: Tokens,
    strict: bool = False,
    base: Path | None = None,
) -> BuildResult:
    """Render *spec* to a .pptx at *out*."""
    pptx = require("pptx", "pptx", "A .pptx deliverable")
    warnings = strict_gate(spec, strict=strict)
    base = base or Path.cwd()

    prs = pptx.Presentation()
    prs.slide_width = pptx.util.Inches(SLIDE_W)
    prs.slide_height = pptx.util.Inches(SLIDE_H)

    deck = _Deck(prs, tokens, spec)
    deck.cover()

    rendered = 0
    if spec.unverified():
        deck.next_slide("Unverified figures")
        deck.y += 0.1
        _callout(
            deck,
            Block(
                type="callout",
                tone="warn",
                text=(
                    f"{len(spec.unverified())} block(s) in this deck carry figures with no cited "
                    "source. Treat those numbers as unverified until they are sourced."
                ),
            ),
        )

    for block in spec.blocks:
        kind = block.type
        if kind == "heading":
            _heading(deck, block)
        elif kind == "paragraph":
            deck.text(block.text, size=SIZE["body"], color="ink")
        elif kind in ("bullets", "numbered"):
            _bullets(deck, block, numbered=(kind == "numbered"))
        elif kind == "table":
            _table(deck, block, spec.locale)
        elif kind == "chart":
            _chart(deck, block)
        elif kind == "image":
            _image(deck, block, base)
        elif kind == "quote":
            _quote(deck, block)
        elif kind == "callout":
            _callout(deck, block)
        elif kind == "page_break":
            deck.next_slide(deck.title)
            continue
        rendered += 1
        deck.note(block)

    cited = sources(spec.blocks)
    if cited:
        deck.next_slide("Sources")
        deck.y += 0.05
        for number, label in cited:
            deck.text(f"[{number}]   {label}", size=SIZE["small"], color="muted", mono=True,
                      space_after=0.02)

    deck._flush_notes()
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out))

    return BuildResult(
        path=out,
        kind="pptx",
        blocks=rendered,
        unverified=len(spec.unverified()),
        warnings=warnings,
        meta={"emitter": "python-pptx", "slides": deck.slides},
    )
