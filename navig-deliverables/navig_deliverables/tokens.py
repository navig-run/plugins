"""Brand tokens — the one place a colour, a font or a margin is decided.

Both emitters read :class:`Tokens`; neither hard-codes a hex value. That is what makes M4
(five templates, one spec) a config change instead of a rewrite, and it is the prerequisite for
any future HTML/UI emitter.

Tokens ship as JSON under ``templates/<id>/tokens.json`` so a user can drop their own brand
into ``~/.navig/deliverables/templates/`` without touching code.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from navig_deliverables.spec import DeliverableError

BUILTIN_DIR = Path(__file__).resolve().parent / "templates"

#: Where a user's own templates are looked up (after the built-ins, so ids collide loudly).
USER_DIR_NAME = "deliverables/templates"


@dataclass
class Tokens:
    """A brand: colours, fonts, type scale, page geometry."""

    id: str
    label: str = ""
    colors: dict[str, str] = field(default_factory=dict)
    fonts: dict[str, str] = field(default_factory=dict)
    sizes: dict[str, float] = field(default_factory=dict)
    margins: dict[str, float] = field(default_factory=dict)
    footer: str = ""

    def color(self, name: str, default: str = "111111") -> str:
        return self.colors.get(name, default)

    def font(self, name: str, default: str = "Segoe UI") -> str:
        return self.fonts.get(name, default)

    def size(self, name: str, default: float = 10.5) -> float:
        return float(self.sizes.get(name, default))

    def margin(self, name: str, default: float = 0.9) -> float:
        return float(self.margins.get(name, default))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "colors": self.colors,
            "fonts": self.fonts,
            "sizes": self.sizes,
            "margins": self.margins,
            "footer": self.footer,
        }


def _user_dir() -> Path:
    """``~/.navig/deliverables/templates`` — the user's own brands."""
    root = os.environ.get("NAVIG_CONFIG_DIR")
    base = Path(root) if root else Path.home() / ".navig"
    return base / USER_DIR_NAME


def _read(path: Path) -> Tokens:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DeliverableError(f"template {path} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise DeliverableError(f"template {path} must be an object")
    tid = str(raw.get("id") or path.parent.name)
    return Tokens(
        id=tid,
        label=str(raw.get("label") or tid),
        colors={str(k): str(v).lstrip("#") for k, v in (raw.get("colors") or {}).items()},
        fonts={str(k): str(v) for k, v in (raw.get("fonts") or {}).items()},
        sizes={str(k): float(v) for k, v in (raw.get("sizes") or {}).items()},
        margins={str(k): float(v) for k, v in (raw.get("margins") or {}).items()},
        footer=str(raw.get("footer") or ""),
    )


def _search_dirs() -> list[Path]:
    """User brands first — so a user copy SHADOWS a built-in id instead of losing to it."""
    return [_user_dir(), BUILTIN_DIR]


USER_DIR: Path = _user_dir()


def list_templates() -> list[Tokens]:
    """Every template id found, built-ins first then user brands."""
    found: dict[str, Tokens] = {}
    for directory in _search_dirs():
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*/tokens.json")):
            try:
                tokens = _read(path)
            except DeliverableError:
                continue
            found.setdefault(f"{tokens.id}", tokens)
    return list(found.values())


def load_tokens(name: str | Path = "navig") -> Tokens:
    """Load tokens by template id, or by a direct path to a ``tokens.json``.

    A path is accepted because the first thing a user does is copy a built-in and edit it;
    forcing them to install it as a template id first would be friction for no gain.
    """
    if isinstance(name, Path) or (isinstance(name, str) and name.endswith(".json")):
        path = Path(name)
        if not path.is_file():
            raise DeliverableError(f"template file not found: {path}")
        return _read(path)
    if not name:
        name = "navig"
    for directory in _search_dirs():
        path = directory / name / "tokens.json"
        if path.is_file():
            return _read(path)
    known = ", ".join(t.id for t in list_templates()) or "none"
    raise DeliverableError(f"unknown template {name!r} — available: {known}")
