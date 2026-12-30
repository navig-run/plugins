"""XLSX emitter — XlsxWriter: one sheet, native charts, numbers that stay numbers.

Mirrors ``render/docx.py`` block for block — the same spec, in the same order, with the
same honesty rules — and differs only where a spreadsheet is the better instrument:

* **A number is written as a number.** Word has to print ``1,204``; a cell can hold
  ``1204`` with a format, so Excel can still sum it. The displayed text is exactly what
  ``fmt_cell`` would render for locale ``en``; other locales are written pre-formatted,
  because a workbook's grouping follows the READER's Excel locale, not the spec's.
* **Charts are native** (``add_chart``), not rastered — a figure in a spreadsheet that
  cannot be edited is a picture of a spreadsheet.
* **Provenance has two homes**: the workbook properties (File → Info, where Excel
  actually shows it) and the printed footer, which carries the same line the docx
  footer carries, with ``&P`` where Word carries a PAGE field.

Gridlines are hidden and the table gets hairline separators — NAVIG's frames, not
Excel's default lattice.
"""

from __future__ import annotations

import math
from pathlib import Path

from navig_deliverables.render._common import (
    BuildResult,
    built_at,
    fmt_cell,
    is_number,
    provenance_line,
    require,
    sources,
    strict_gate,
)
from navig_deliverables.spec import Block, DeliverableError, ReportSpec
from navig_deliverables.tokens import Tokens

#: Gutter column, then the prose/table columns everything else is written into.
GUTTER = 1
CONTENT_COLS = 8
COL_WIDTH = 13
#: Points per wrapped line in a merged row — Excel will not auto-fit a merged cell.
LINE_POINTS = 14.0
CHARS_PER_LINE = CONTENT_COLS * COL_WIDTH - 4
SHEET_NAME = "Report"
DATA_SHEET_PREFIX = "__data"


def _hex(color: str) -> str:
    return color.lstrip("#")


def _formats(workbook, tokens: Tokens) -> dict:
    """Every format in one place, so a block cannot invent a style."""
    ink = _hex(tokens.color("ink"))
    muted = _hex(tokens.color("muted"))
    hairline = _hex(tokens.color("hairline"))
    accent = _hex(tokens.color("accent"))
    accent_soft = _hex(tokens.color("accent_soft"))
    warn = _hex(tokens.color("warn"))
    warn_soft = _hex(tokens.color("warn_soft"))
    ok = _hex(tokens.color("ok"))
    body, heading, mono = tokens.font("body"), tokens.font("heading"), tokens.font("mono")

    def base(**kw):
        return workbook.add_format({"font_name": body, "font_size": tokens.size("body"),
                                    "font_color": ink, **kw})

    return {
        "title": workbook.add_format({
            "font_name": heading, "font_size": tokens.size("title"), "bold": True,
            "font_color": ink, "bottom": 2, "bottom_color": accent,
        }),
        "subtitle": workbook.add_format({
            "font_name": body, "font_size": tokens.size("subtitle"), "font_color": muted,
        }),
        "meta": workbook.add_format({
            "font_name": mono, "font_size": tokens.size("small"), "font_color": muted,
        }),
        "h1": workbook.add_format({
            "font_name": heading, "font_size": tokens.size("h1"), "bold": True,
            "font_color": ink, "bottom": 1, "bottom_color": hairline,
        }),
        "h2": workbook.add_format({"font_name": heading, "font_size": tokens.size("h2"),
                                   "bold": True, "font_color": ink}),
        "h3": workbook.add_format({"font_name": heading, "font_size": tokens.size("h3"),
                                   "bold": True, "font_color": ink}),
        "body": base(text_wrap=True, valign="top"),
        "bullet": base(text_wrap=True, valign="top"),
        "caption": workbook.add_format({
            "font_name": mono, "font_size": tokens.size("small"), "font_color": muted,
            "text_wrap": True, "valign": "top",
        }),
        "header": workbook.add_format({
            "font_name": heading, "font_size": tokens.size("table"), "bold": True,
            "font_color": ink, "bg_color": accent_soft, "bottom": 1, "bottom_color": hairline,
            "text_wrap": True, "valign": "top",
        }),
        "cell": workbook.add_format({
            "font_size": tokens.size("table"), "font_color": ink, "valign": "top",
            "bottom": 1, "bottom_color": hairline,
        }),
        "cell_num": workbook.add_format({
            "font_name": mono, "font_size": tokens.size("table"), "font_color": ink,
            "valign": "top", "align": "right", "num_format": "#,##0",
            "bottom": 1, "bottom_color": hairline,
        }),
        "cell_num_1dp": workbook.add_format({
            "font_name": mono, "font_size": tokens.size("table"), "font_color": ink,
            "valign": "top", "align": "right", "num_format": "#,##0.0",
            "bottom": 1, "bottom_color": hairline,
        }),
        "quote": workbook.add_format({
            "font_name": body, "font_size": tokens.size("subtitle"), "italic": True,
            "font_color": ink, "text_wrap": True, "valign": "top",
            "left": 3, "left_color": accent, "indent": 1,
        }),
        "callout_info": base(text_wrap=True, valign="top", bg_color=accent_soft, indent=1),
        "callout_warn": base(text_wrap=True, valign="top", bg_color=warn_soft, indent=1),
        "callout_ok": base(text_wrap=True, valign="top", bg_color=accent_soft, indent=1),
        "label_warn": workbook.add_format({
            "font_name": mono, "font_size": tokens.size("small"), "bold": True,
            "font_color": warn, "bg_color": warn_soft,
        }),
        "label_ok": workbook.add_format({
            "font_name": mono, "font_size": tokens.size("small"), "bold": True,
            "font_color": ok, "bg_color": accent_soft,
        }),
        "label_info": workbook.add_format({
            "font_name": mono, "font_size": tokens.size("small"), "bold": True,
            "font_color": accent, "bg_color": accent_soft,
        }),
        "sources": workbook.add_format({
            "font_name": mono, "font_size": tokens.size("small"), "font_color": muted,
            "text_wrap": True, "valign": "top",
        }),
        "_palette": [accent, muted, ink, warn],
        "_accent": accent,
    }


class _Sheet:
    """Row cursor + the two operations every block needs: a merged line and a table cell."""

    def __init__(self, workbook, formats: dict):
        self.workbook = workbook
        self.f = formats
        self.ws = workbook.add_worksheet(SHEET_NAME)
        self.ws.hide_gridlines(2)
        self.ws.set_column(0, 0, 2.5)
        self.ws.set_column(1, CONTENT_COLS, COL_WIDTH)
        self.columns = CONTENT_COLS  # widest layout so far: a table may need more
        self.row = 0
        self.page_breaks: list[int] = []

    def prose(self, text: str, fmt, *, height: float | None = None) -> None:
        """One wrapped line of text merged across the content columns."""
        end = GUTTER + CONTENT_COLS - 1
        self.ws.merge_range(self.row, GUTTER, self.row, end, text, fmt)
        lines = max(1, math.ceil(len(str(text)) / CHARS_PER_LINE))
        self.ws.set_row(self.row, height if height is not None else lines * LINE_POINTS + 4)
        self.row += 1

    def callout(self, tone: str, label: str, text: str) -> None:
        """A tinted row with its label in its own cell — the docx callout, in a cell.

        The label cannot ride INSIDE a merged range as rich text (xlsxwriter writes rich
        strings only outside merges), so it gets the first column and keeps its colour.
        """
        end = GUTTER + CONTENT_COLS - 1
        text_fmt = {"warn": self.f["callout_warn"], "ok": self.f["callout_ok"]}.get(
            tone, self.f["callout_info"]
        )
        label_fmt = {"warn": self.f["label_warn"], "ok": self.f["label_ok"]}.get(
            tone, self.f["label_info"]
        )
        self.ws.write(self.row, GUTTER, label, label_fmt)
        self.ws.merge_range(self.row, GUTTER + 1, self.row, end, text, text_fmt)
        lines = max(1, math.ceil(len(text) / (CHARS_PER_LINE - COL_WIDTH)))
        self.ws.set_row(self.row, lines * LINE_POINTS + 6)
        self.row += 1

    def spacer(self, points: float = 6) -> None:
        self.ws.set_row(self.row, points)
        self.row += 1


def _write_table(sheet: _Sheet, block: Block, spec: ReportSpec, tokens: Tokens) -> None:
    """Header + rows, numbers right-aligned in a numeric cell."""
    if block.caption:
        sheet.prose(block.caption, sheet.f["caption"])

    cols = block.columns
    if len(cols) > sheet.columns:
        sheet.ws.set_column(GUTTER + sheet.columns, GUTTER + len(cols) - 1, COL_WIDTH)
        sheet.columns = len(cols)
    for index, name in enumerate(cols):
        sheet.ws.write(sheet.row, GUTTER + index, str(name), sheet.f["header"])
    sheet.ws.set_row(sheet.row, 20)
    sheet.row += 1

    for row in block.rows:
        for index, value in enumerate(row):
            col = GUTTER + index
            if is_number(value):
                fmt = sheet.f["cell_num_1dp"] if isinstance(value, float) else sheet.f["cell_num"]
                sheet.ws.write_number(sheet.row, col, float(value), fmt)
            else:
                sheet.ws.write(sheet.row, col, fmt_cell(value, spec.locale), sheet.f["cell"])
        sheet.row += 1
    sheet.spacer(8)


def _write_chart(sheet: _Sheet, block: Block, tokens: Tokens, index: int) -> None:
    """A native chart fed from a hidden helper sheet — editable in Excel, not a picture."""
    labels = [str(x) for x in (block.labels or [])]
    series = [s for s in (block.series or []) if s.get("values")]
    if not labels or not series:
        sheet.prose(block.caption or block.title or "chart (no data)", sheet.f["caption"])
        return

    data_name = f"{DATA_SHEET_PREFIX}{index}"
    data = sheet.workbook.add_worksheet(data_name)
    data.hide()
    data.write_row(0, 1, labels)
    for i, s in enumerate(series):
        data.write(i + 1, 0, str(s.get("name") or f"series {i + 1}"))
        values = [float(v) if is_number(v) else 0.0 for v in s["values"][: len(labels)]]
        values += [0.0] * (len(labels) - len(values))
        data.write_row(i + 1, 1, values)

    kind = {"line": "line", "bar": "bar", "pie": "pie", "area": "area"}.get(
        str(block.kind).lower(), "column"
    )
    chart = sheet.workbook.add_chart({"type": kind})
    palette = sheet.f["_palette"]
    for i, s in enumerate(series):
        colour = palette[i % len(palette)]
        series_opts: dict = {
            "name": [data_name, i + 1, 0],
            "categories": [data_name, 0, 1, 0, len(labels)],
            "values": [data_name, i + 1, 1, i + 1, len(labels)],
        }
        if kind in ("column", "bar"):
            series_opts["fill"] = {"color": colour}
        elif kind in ("line", "area"):
            series_opts["line"] = {"color": colour, "width": 2.25}
        chart.add_series(series_opts)
    if block.title:
        chart.set_title({"name": block.title})
    chart.set_legend({"position": "bottom"})
    chart.set_style(2)

    caption = block.caption or block.title or ""
    if caption:
        sheet.prose(caption, sheet.f["caption"])
    anchor_row = sheet.row
    sheet.ws.insert_chart(anchor_row, GUTTER, chart, {"x_scale": 1.45, "y_scale": 1.25})
    sheet.ws.set_row(anchor_row, 240)
    sheet.row += 1
    sheet.spacer(8)


def _write_image(sheet: _Sheet, block: Block, base: Path) -> None:
    path = Path(block.path)
    if not path.is_absolute():
        path = (base / path).resolve()
    if not path.is_file():
        raise DeliverableError(f"image not found: {path}")

    x_scale = y_scale = 1.0
    try:
        from PIL import Image

        with Image.open(path) as img:
            if img.width > 640:
                x_scale = y_scale = 640 / img.width
    except Exception:  # noqa: BLE001 — Pillow absent or an unreadable header: natural size
        pass

    sheet.ws.insert_image(sheet.row, GUTTER, str(path), {"x_scale": x_scale, "y_scale": y_scale})
    sheet.ws.set_row(sheet.row, int(360 * y_scale))
    sheet.row += 1
    if block.alt:
        sheet.prose(block.alt, sheet.f["caption"])


def build(
    spec: ReportSpec,
    out: Path,
    *,
    tokens: Tokens,
    strict: bool = False,
    base: Path | None = None,
) -> BuildResult:
    """Render *spec* to an .xlsx at *out*. Returns what happened."""
    xlsxwriter = require("xlsxwriter", "xlsx", "An .xlsx deliverable")
    warnings = strict_gate(spec, strict=strict)
    base = base or Path.cwd()

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(out.name + ".part")

    workbook = xlsxwriter.Workbook(str(part))
    ok = False
    try:
        formats = _formats(workbook, tokens)
        sheet = _Sheet(workbook, formats)
        sheet.ws.set_paper(9)  # A4 — the paper the docx emitter sizes to
        sheet.ws.set_margins(*(tokens.margin(side) for side in ("left", "right", "top", "bottom")))
        sheet.ws.fit_to_pages(1, 0)

        workbook.set_properties({
            "title": spec.title,
            "author": spec.author or "NAVIG",
            "subject": spec.subtitle,
            "comments": provenance_line(spec, tokens, len(spec.unverified()), built_at()),
        })

        sheet.prose(spec.title, formats["title"], height=tokens.size("title") * 1.6)
        if spec.subtitle:
            sheet.prose(spec.subtitle, formats["subtitle"])
        meta = "  ·  ".join(x for x in (spec.author, spec.date) if x)
        if meta:
            sheet.prose(meta, formats["meta"])
        sheet.spacer(8)

        if spec.unverified():
            sheet.callout(
                "warn",
                "WARNING",
                f"{len(spec.unverified())} block(s) in this document carry figures with no "
                "cited source. Treat those numbers as unverified until they are sourced.",
            )

        rendered = 0
        first_heading_seen = False

        for block in spec.blocks:
            kind = block.type
            if kind == "heading":
                if block.level == 1 and first_heading_seen:
                    sheet.page_breaks.append(max(sheet.row - 1, 0))
                first_heading_seen = first_heading_seen or block.level == 1
                sheet.prose(
                    block.text,
                    {1: formats["h1"], 2: formats["h2"]}.get(block.level, formats["h3"]),
                    height=formats_key_size(tokens, block.level) * 1.7,
                )
            elif kind == "paragraph":
                sheet.prose(block.text, formats["body"])
            elif kind in ("bullets", "numbered"):
                for i, item in enumerate(block.items, start=1):
                    prefix = "•  " if kind == "bullets" else f"{i}.  "
                    sheet.prose(prefix + item, formats["bullet"])
            elif kind == "table":
                _write_table(sheet, block, spec, tokens)
            elif kind == "chart":
                _write_chart(sheet, block, tokens, rendered)
            elif kind == "image":
                _write_image(sheet, block, base)
            elif kind == "quote":
                sheet.prose(block.text, formats["quote"])
                if block.attribution:
                    sheet.prose(f"— {block.attribution}", formats["caption"])
            elif kind == "callout":
                label = {"warn": "WARNING", "ok": "OK", "info": "NOTE"}[block.tone]
                sheet.callout(block.tone, label, block.text)
            elif kind == "page_break":
                sheet.page_breaks.append(sheet.row)
                sheet.spacer(4)
            rendered += 1

        cited = sources(spec.blocks)
        if cited:
            sheet.spacer(6)
            sheet.prose("Sources", formats["h2"])
            for number, label in cited:
                sheet.prose(f"[{number}]  {label}", formats["sources"])

        if sheet.page_breaks:
            sheet.ws.set_h_pagebreaks(sorted(set(sheet.page_breaks)))
        sheet.ws.set_footer(
            f"&L{provenance_line(spec, tokens, len(spec.unverified()), built_at())}&R&P / &N"
        )
        ok = True
    finally:
        workbook.close()
        if not ok:
            part.unlink(missing_ok=True)

    part.replace(out)

    return BuildResult(
        path=out,
        kind="xlsx",
        blocks=rendered,
        unverified=len(spec.unverified()),
        warnings=warnings,
        meta={"emitter": "xlsxwriter"},
    )


def formats_key_size(tokens: Tokens, level: int) -> float:
    """Heading size for *level* — the same numbers the docx styles use."""
    return float(tokens.size({1: "h1", 2: "h2", 3: "h3"}.get(level, "h3")))
