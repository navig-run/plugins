"""Emitter dispatch: suffix in, one typed spec, a file out.

Emitters are imported LAZILY. A machine without python-docx must still be able to run
`navig deliverable validate`, `templates` and `doctor` — the plugin names what is missing
instead of failing at import.
"""

from __future__ import annotations

import importlib
from pathlib import Path

from navig_deliverables.render._common import (
    EXTRA_REQUIREMENTS,
    BuildResult,
    fmt_cell,
    fmt_number,
    provenance_line,
    require,
    sources,
    strict_gate,
)
from navig_deliverables.spec import DeliverableError, ReportSpec
from navig_deliverables.tokens import Tokens, load_tokens

#: output suffix → emitter id
FORMATS: dict[str, str] = {".docx": "docx", ".pptx": "pptx", ".xlsx": "xlsx"}

#: emitter id → (module, extra, engine requirement)
EMITTERS: dict[str, tuple[str, str, str]] = {
    "docx": ("navig_deliverables.render.docx", "docx", "python-docx>=1.1.0"),
    "pptx": ("navig_deliverables.render.pptx", "pptx", "python-pptx>=0.6.23"),
    "xlsx": ("navig_deliverables.render.xlsx", "xlsx", "XlsxWriter>=3.2"),
}

#: Emitters declared but not yet written (M2 shipped the spreadsheet). Saying so is
#: better than a traceback: an empty dict is the goal, not a placeholder.
UNBUILT: dict[str, str] = {}


def emitter_for(path: str | Path) -> str:
    """Which emitter writes this path, or a clear error listing what we can write."""
    suffix = Path(path).suffix.lower()
    kind = FORMATS.get(suffix)
    if not kind:
        raise DeliverableError(
            f"cannot write {suffix or 'no extension'} — output must be one of "
            f"{', '.join(sorted(FORMATS))}"
        )
    return kind


def available() -> dict[str, tuple[bool, str]]:
    """``{emitter: (importable, requirement)}`` — what `doctor` prints."""
    out: dict[str, tuple[bool, str]] = {}
    for kind, (module, _extra, requirement) in EMITTERS.items():
        if kind in UNBUILT:
            out[kind] = (False, requirement)
            continue
        try:
            importlib.import_module(module)
        except Exception:  # noqa: BLE001 — any import failure means "not available"
            out[kind] = (False, requirement)
            continue
        # the module imports cleanly; its ENGINE is checked next (both are lazy)
        engine = {"docx": "docx", "pptx": "pptx", "xlsx": "xlsxwriter"}[kind]
        try:
            require(engine, kind, kind.upper())
        except DeliverableError:
            out[kind] = (False, requirement)
        else:
            out[kind] = (True, requirement)
    return out


def build(
    spec: ReportSpec,
    out: str | Path,
    *,
    tokens: Tokens | str | Path | None = None,
    strict: bool = False,
    base: str | Path | None = None,
) -> BuildResult:
    """Validate, then render *spec* to *out*.

    The spec is validated here as well as at parse time so a caller that built a ``ReportSpec``
    by hand (a Block says what it says) gets the same errors as one that read JSON.
    """
    problems = spec.validate()
    if problems:
        raise DeliverableError("spec is not renderable:\n  - " + "\n  - ".join(problems))

    kind = emitter_for(out)
    if kind in UNBUILT:
        raise DeliverableError(
            f"the {kind} emitter is {UNBUILT[kind]} — `navig deliverable doctor` shows "
            "what this install can write"
        )

    module = importlib.import_module(EMITTERS[kind][0])
    resolved = load_tokens(tokens or spec.template) if not isinstance(tokens, Tokens) else tokens
    return module.build(
        spec,
        Path(out),
        tokens=resolved,
        strict=strict,
        base=Path(base) if base else Path.cwd(),
    )


__all__ = [
    "EMITTERS",
    "EXTRA_REQUIREMENTS",
    "FORMATS",
    "UNBUILT",
    "BuildResult",
    "available",
    "build",
    "emitter_for",
    "fmt_cell",
    "fmt_number",
    "provenance_line",
    "sources",
    "strict_gate",
    "require",
]
