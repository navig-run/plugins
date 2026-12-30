"""Shared renderer plumbing: number formatting, provenance, the chart raster, the result type.

Everything an emitter might be tempted to compute lives here instead, so the .docx and the
.pptx cannot disagree about a value. Emitters lay things out; this module decides what a
number looks like.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from navig_deliverables.spec import Block, DeliverableError, ReportSpec
from navig_deliverables.tokens import Tokens

#: Extra → pip requirement, for the "install this" messages. One source of truth.
EXTRA_REQUIREMENTS: dict[str, str] = {
    "docx": "python-docx>=1.1.0",
    "pptx": "python-pptx>=0.6.23",
    "xlsx": "XlsxWriter>=3.2",
    "charts": "Pillow>=10.0.0",
}


@dataclass
class BuildResult:
    """What a build actually did — printed by the CLI, asserted by the tests."""

    path: Path
    kind: str
    blocks: int
    unverified: int
    warnings: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "kind": self.kind,
            "bytes": self.size,
            "blocks": self.blocks,
            "unverified": self.unverified,
            "warnings": self.warnings,
            **self.meta,
        }


def require(module: str, extra: str, purpose: str) -> Any:
    """Import an optional engine, or explain exactly how to get it.

    Lazy on purpose: a bare install must still answer `navig deliverable validate` and
    `doctor`. The message names the extra, because "ModuleNotFoundError: docx" is not an
    instruction.
    """
    try:
        return __import__(module)
    except ImportError as exc:
        raise DeliverableError(
            f"{purpose} needs {EXTRA_REQUIREMENTS.get(extra, extra)} — install it with\n"
            f"    pip install 'navig-deliverables[{extra}]'"
        ) from exc


# ── numbers ────────────────────────────────────────────────────────────────

_LOCALES = {
    "en": {"thousands": ",", "decimal": "."},
    "de": {"thousands": ".", "decimal": ","},
    "fr": {"thousands": " ", "decimal": ","},
    "es": {"thousands": ".", "decimal": ","},
}


def fmt_number(value: float | int, locale: str = "en") -> str:
    """Format a number for display. The ONE place rounding is decided.

    Integers keep no decimals (`1,200`), floats keep one (`12.4`) — a spec author who needs
    precision passes a string instead, which is rendered verbatim.
    """
    marks = _LOCALES.get(locale, _LOCALES["en"])
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return f"{value:,}".replace(",", marks["thousands"])
    parsed = float(value)
    if parsed.is_integer():
        text = f"{int(parsed):,}"
    else:
        text = f"{parsed:,.1f}"
    return text.replace(",", marks["thousands"]).replace(".", marks["decimal"])


def fmt_cell(value: Any, locale: str = "en") -> str:
    """A table cell, formatted once. Strings pass through untouched."""
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return fmt_number(value, locale)
    return str(value)


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# ── provenance ─────────────────────────────────────────────────────────────

def built_at() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def provenance_line(spec: ReportSpec, tokens: Tokens, unverified: int, built: str) -> str:
    """The footer every emitter carries. Honest about what is unverified."""
    parts = [tokens.footer or "Built by NAVIG"]
    parts.append(f"template {tokens.id}")
    parts.append(built)
    cited = spec.evidence_count()
    parts.append(f"{cited} cited block{'s' if cited != 1 else ''}" if cited else "no citations")
    if unverified:
        parts.append(f"{unverified} unverified figure block{'s' if unverified != 1 else ''}")
    return "  ·  ".join(parts)


def sources(blocks: list[Block]) -> list[tuple[int, str]]:
    """``[(block_number, evidence_label)]`` deduped in document order — the Sources section."""
    seen: dict[str, int] = {}
    out: list[tuple[int, str]] = []
    for number, block in enumerate(blocks, start=1):
        for item in block.evidence:
            label = item.label()
            if label not in seen:
                seen[label] = number
                out.append((number, label))
    return out


def strict_gate(spec: ReportSpec, *, strict: bool) -> list[str]:
    """Refuse an unsourced figure in ``--strict`` mode; otherwise return a warning."""
    missing = spec.unverified()
    if not missing:
        return []
    where = ", ".join(f"block {n}" for n in missing)
    if strict:
        raise DeliverableError(
            f"--strict: {len(missing)} block(s) carry figures with no evidence ({where}).\n"
            "Add `evidence` to each, or build without --strict to mark the document unverified."
        )
    return [f"{len(missing)} block(s) with figures have no evidence ({where}) — marked in the footer"]


# ── the chart raster (DOCX has no native chart support via python-docx) ────

_PALETTE_FALLBACK = ("2CB9B0", "5A6470", "0E1116", "B45309")


def _rgb(hex_color: str) -> tuple[int, int, int]:
    value = hex_color.lstrip("#")
    if len(value) == 3:
        value = "".join(c * 2 for c in value)
    try:
        return tuple(int(value[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return (17, 17, 17)


def _font(size: int, bold: bool = False):  # noqa: ANN202 - PIL font object
    from PIL import ImageFont

    names = ["segoeuib.ttf" if bold else "segoeui.ttf", "arialbd.ttf" if bold else "arial.ttf",
             "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"]
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def chart_png(block: Block, tokens: Tokens, out: Path, *, width: int = 1000, height: int = 430) -> Path:
    """Rasterise a chart block with Pillow. Bars/lines only — enough for a report figure.

    DOCX cannot hold a native chart through python-docx; PNG is the honest fallback the plan
    allows, and it is generated from the SAME spec data, never a screenshot.
    """
    require("PIL", "charts", "A chart in a .docx")
    from PIL import Image, ImageDraw

    locale = "en"
    pad_l, pad_r, pad_t, pad_b = 74, 34, 54, 58
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    ink, muted, hair = _rgb(tokens.color("ink")), _rgb(tokens.color("muted")), _rgb(tokens.color("hairline"))
    accent = _rgb(tokens.color("accent"))
    palette = [accent, muted, ink, _rgb(tokens.color("warn"))]

    series = block.series or []
    labels = block.labels or []
    values = [float(v) for s in series for v in (s.get("values") or []) if is_number(v)]
    top = max(values) if values else 1.0
    bottom = min(0.0, min(values) if values else 0.0)
    span = (top - bottom) or 1.0

    def y_of(value: float) -> float:
        usable = height - pad_t - pad_b
        return pad_t + usable - ((value - bottom) / span) * usable

    # title
    if block.title:
        draw.text((pad_l, 20), block.title, fill=ink, font=_font(19, bold=True))

    # gridlines + y labels (4 steps)
    for step in range(5):
        value = bottom + span * step / 4
        y = y_of(value)
        draw.line([(pad_l, y), (width - pad_r, y)], fill=hair, width=1)
        text = fmt_number(round(value, 2) if value % 1 else int(value), locale)
        draw.text((12, y - 9), text, fill=muted, font=_font(14))

    # baseline
    draw.line([(pad_l, y_of(0)), (width - pad_r, y_of(0))], fill=muted, width=2)

    plot_w = width - pad_l - pad_r
    group_w = plot_w / max(len(labels), 1)
    bar_slots = max(len(series), 1)
    bar_w = max(8.0, (group_w * 0.62) / bar_slots)

    if block.kind == "line":
        for si, s in enumerate(series):
            pts = []
            for i, raw in enumerate(s.get("values") or []):
                x = pad_l + group_w * (i + 0.5)
                pts.append((x, y_of(float(raw))))
            if len(pts) > 1:
                draw.line(pts, fill=palette[si % len(palette)], width=3)
            for x, y in pts:
                draw.ellipse([x - 5, y - 5, x + 5, y + 5], fill=palette[si % len(palette)])
    else:
        for si, s in enumerate(series):
            for i, raw in enumerate(s.get("values") or []):
                value = float(raw)
                group_x = pad_l + group_w * i + group_w * 0.19
                x0 = group_x + bar_w * si
                y0, y1 = y_of(max(value, 0)), y_of(min(value, 0))
                draw.rectangle([x0, y0, x0 + bar_w - 2, y1], fill=palette[si % len(palette)])

    # x labels
    for i, label in enumerate(labels):
        x = pad_l + group_w * (i + 0.5)
        text = str(label)
        w = draw.textlength(text, font=_font(14))
        draw.text((x - w / 2, height - pad_b + 14), text, fill=muted, font=_font(14))

    # legend (only when it earns its space)
    if len(series) > 1:
        x = pad_l
        for si, s in enumerate(series):
            draw.rectangle([x, 22, x + 14, 32], fill=palette[si % len(palette)])
            draw.text((x + 20, 20), str(s.get("name") or f"series {si + 1}"), fill=ink, font=_font(14))
            x += 34 + draw.textlength(str(s.get("name") or ""), font=_font(14))

    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, format="PNG")
    return out
