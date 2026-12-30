"""``ReportSpec`` — one typed document, every emitter reading the same object.

Why a spec instead of a template per format: the plan's whole bet is that the deck and the
memo can never disagree. Emitters therefore *may not compute* — every number is resolved and
formatted HERE, so a value that reads "12.4%" in the deck cannot read "12%" in the memo.

Two rules this module enforces:

1. **A number needs a source.** ``unverified()`` names the blocks that carry figures with no
   ``evidence``. ``build --strict`` refuses them; the default build renders and says so in the
   provenance line. A deck full of invented ARR is worse than no deck.
2. **Unknown is an error, not a shrug.** An unrecognised block type fails validation with the
   index, because silently dropping a block is how a deliverable ships incomplete.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BLOCK_TYPES: tuple[str, ...] = (
    "heading",
    "paragraph",
    "bullets",
    "numbered",
    "table",
    "chart",
    "image",
    "quote",
    "callout",
    "page_break",
)

EVIDENCE_KINDS: tuple[str, ...] = ("file", "url", "recall", "chat", "command", "note")

CHART_KINDS: tuple[str, ...] = ("bar", "column", "line")

TONE: tuple[str, ...] = ("info", "warn", "ok")

#: Blocks whose content is numeric — the ones the evidence rule applies to.
NUMERIC_BLOCK_TYPES: tuple[str, ...] = ("table", "chart")

_LEVEL_LIMIT = 3
_MAX_HEADING_LEVEL = _LEVEL_LIMIT


class DeliverableError(Exception):
    """A spec could not be read, or an emitter could not do what was asked.

    The CLI maps this to exit code 1 (an operation failed) and uses exit 2 only for usage
    errors, matching navig's plugin contract.
    """


@dataclass
class Evidence:
    """Where one claim came from. ``kind`` names the surface, ``ref`` the thing.

    ``file`` → a path in the space; ``url`` → a page; ``recall``/``chat`` → a stored id;
    ``command`` → a navig verb whose output was read; ``note`` → operator-supplied.
    """

    kind: str
    ref: str
    locator: str = ""

    @classmethod
    def from_dict(cls, raw: Any) -> Evidence:
        if isinstance(raw, str):
            # A bare string is a file/url reference — the common case in hand-written specs.
            return cls("url" if "://" in raw else "file", raw)
        if not isinstance(raw, dict):
            raise DeliverableError(f"evidence must be a string or an object, got {type(raw).__name__}")
        kind = str(raw.get("kind") or "file")
        ref = str(raw.get("ref") or "")
        if not ref:
            raise DeliverableError("evidence is missing `ref`")
        if kind not in EVIDENCE_KINDS:
            raise DeliverableError(
                f"unknown evidence kind {kind!r} — one of {', '.join(EVIDENCE_KINDS)}"
            )
        return cls(kind, ref, str(raw.get("locator") or ""))

    def label(self) -> str:
        """Compact one-line form used in footers and speaker notes."""
        where = f"{self.ref}:{self.locator}" if self.locator else self.ref
        return f"{self.kind}:{where}"


@dataclass
class Block:
    """One piece of a report. Every field is optional; ``type`` decides which are meaningful.

    One flat dataclass rather than a class per type on purpose: three emitters each need the
    same cheap access, and a per-type hierarchy buys nothing at this size.
    """

    type: str
    text: str = ""
    level: int = 1
    items: list[str] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    kind: str = "column"
    title: str = ""
    labels: list[str] = field(default_factory=list)
    series: list[dict[str, Any]] = field(default_factory=list)
    path: str = ""
    alt: str = ""
    caption: str = ""
    tone: str = "info"
    attribution: str = ""
    evidence: list[Evidence] = field(default_factory=list)

    # ── construction ────────────────────────────────────────────────────────
    @classmethod
    def from_dict(cls, raw: Any) -> Block:
        if not isinstance(raw, dict):
            raise DeliverableError(f"a block must be an object, got {type(raw).__name__}")
        btype = str(raw.get("type") or "")
        if not btype:
            raise DeliverableError("a block is missing `type`")
        if btype not in BLOCK_TYPES:
            raise DeliverableError(
                f"unknown block type {btype!r} — one of {', '.join(BLOCK_TYPES)}"
            )
        evidence: list[Evidence] = []
        for item in raw.get("evidence") or []:
            evidence.append(Evidence.from_dict(item))
        series: list[dict[str, Any]] = []
        for s in raw.get("series") or []:
            if not isinstance(s, dict):
                raise DeliverableError("chart `series` entries must be objects with name/values")
            series.append({"name": str(s.get("name") or ""), "values": list(s.get("values") or [])})
        rows: list[list[Any]] = []
        for row in raw.get("rows") or []:
            if not isinstance(row, (list, tuple)):
                raise DeliverableError("table `rows` must be a list of lists")
            # Values stay RAW (numbers stay numbers): formatting is decided once, in
            # render._common.fmt_cell, so no emitter can invent its own rounding.
            rows.append(list(row))
        return cls(
            type=btype,
            text=str(raw.get("text") or ""),
            level=int(raw.get("level") or 1),
            items=[str(i) for i in (raw.get("items") or [])],
            columns=[str(c) for c in (raw.get("columns") or [])],
            rows=rows,
            kind=str(raw.get("kind") or "column"),
            title=str(raw.get("title") or ""),
            labels=[str(i) for i in (raw.get("labels") or [])],
            series=series,
            path=str(raw.get("path") or ""),
            alt=str(raw.get("alt") or ""),
            caption=str(raw.get("caption") or ""),
            tone=str(raw.get("tone") or "info"),
            attribution=str(raw.get("attribution") or ""),
            evidence=evidence,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type}
        for name in (
            "text", "items", "columns", "rows", "kind", "title", "labels", "series",
            "path", "alt", "caption", "tone", "attribution",
        ):
            value = getattr(self, name)
            if value:
                out[name] = value
        if self.type == "heading":
            out["level"] = self.level
        if self.evidence:
            out["evidence"] = [
                {"kind": e.kind, "ref": e.ref, **({"locator": e.locator} if e.locator else {})}
                for e in self.evidence
            ]
        return out

    # ── validation ──────────────────────────────────────────────────────────
    def problems(self) -> list[str]:
        """Everything wrong with this block, in words an operator can act on."""
        out: list[str] = []
        if self.type in ("heading", "paragraph", "quote", "callout") and not self.text.strip():
            out.append("text is empty")
        if self.type == "heading" and not 1 <= self.level <= _MAX_HEADING_LEVEL:
            out.append(f"heading level {self.level} is out of range 1..{_MAX_HEADING_LEVEL}")
        if self.type in ("bullets", "numbered"):
            if not self.items:
                out.append("items is empty")
            elif any(not i.strip() for i in self.items):
                out.append("items contains an empty entry")
        if self.type == "table":
            if not self.columns:
                out.append("columns is empty")
            for n, row in enumerate(self.rows):
                if len(row) != len(self.columns):
                    out.append(
                        f"row {n + 1} has {len(row)} cells, expected {len(self.columns)}"
                    )
        if self.type == "chart":
            if self.kind not in CHART_KINDS:
                out.append(f"chart kind {self.kind!r} — one of {', '.join(CHART_KINDS)}")
            if not self.labels:
                out.append("labels is empty")
            if not self.series:
                out.append("series is empty")
            for n, s in enumerate(self.series):
                if len(s.get("values") or []) != len(self.labels):
                    out.append(
                        f"series {s.get('name') or n + 1} has {len(s.get('values') or [])} values "
                        f"for {len(self.labels)} labels"
                    )
                for v in s.get("values") or []:
                    if not isinstance(v, (int, float)):
                        out.append(f"series {s.get('name') or n + 1} has a non-numeric value {v!r}")
                        break
        if self.type == "image" and not self.path.strip():
            out.append("path is empty")
        if self.type == "callout" and self.tone not in TONE:
            out.append(f"tone {self.tone!r} — one of {', '.join(TONE)}")
        return out

    def is_numeric(self) -> bool:
        return self.type in NUMERIC_BLOCK_TYPES


@dataclass
class ReportSpec:
    """A whole document: meta, template id, blocks."""

    meta: dict[str, Any] = field(default_factory=dict)
    template: str = "navig"
    blocks: list[Block] = field(default_factory=list)

    # ── construction ────────────────────────────────────────────────────────
    @classmethod
    def from_dict(cls, raw: Any) -> ReportSpec:
        if not isinstance(raw, dict):
            raise DeliverableError(f"a spec must be a JSON object, got {type(raw).__name__}")
        blocks: list[Block] = []
        for i, item in enumerate(raw.get("blocks") or []):
            try:
                blocks.append(Block.from_dict(item))
            except DeliverableError as exc:
                raise DeliverableError(f"block {i + 1}: {exc}") from exc
        return cls(
            meta=dict(raw.get("meta") or {}),
            template=str(raw.get("template") or "navig"),
            blocks=blocks,
        )

    @classmethod
    def from_json(cls, path: Path) -> ReportSpec:
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise DeliverableError(f"spec not found: {path}") from exc
        except json.JSONDecodeError as exc:
            raise DeliverableError(f"spec is not valid JSON: {exc}") from exc
        return cls.from_dict(raw)

    def to_dict(self) -> dict[str, Any]:
        return {
            "meta": self.meta,
            "template": self.template,
            "blocks": [b.to_dict() for b in self.blocks],
        }

    # ── meta accessors (emitters never reach into the dict) ─────────────────
    @property
    def title(self) -> str:
        return str(self.meta.get("title") or "")

    @property
    def subtitle(self) -> str:
        return str(self.meta.get("subtitle") or "")

    @property
    def author(self) -> str:
        return str(self.meta.get("author") or "")

    @property
    def date(self) -> str:
        return str(self.meta.get("date") or "")

    @property
    def locale(self) -> str:
        return str(self.meta.get("locale") or "en")

    # ── validation ──────────────────────────────────────────────────────────
    def validate(self) -> list[str]:
        """Every problem in the spec. Empty list means it will render."""
        problems: list[str] = []
        if not self.title.strip():
            problems.append("meta.title is empty — a deliverable needs a title")
        if not self.blocks:
            problems.append("blocks is empty — nothing to render")
        for i, block in enumerate(self.blocks):
            for problem in block.problems():
                problems.append(f"block {i + 1} ({block.type}): {problem}")
        return problems

    def unverified(self) -> list[int]:
        """1-based indices of numeric blocks with no evidence attached.

        This is the anti-invention rule, made checkable. ``build --strict`` turns a non-empty
        result into a hard error; the default build renders and labels the document.
        """
        return [i + 1 for i, b in enumerate(self.blocks) if b.is_numeric() and not b.evidence]

    def evidence_count(self) -> int:
        return sum(1 for b in self.blocks if b.evidence)
