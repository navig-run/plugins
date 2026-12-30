"""Frontmatter for shared notes — stdlib only.

navig-sdk ships no YAML (verified), and this plugin must run standalone without core's
``navig.core.yaml_io``, so the format is a deliberately small YAML subset:

* a ``---`` line opens and closes the header — ONLY the first pair counts, so a body may
  itself start with ``---`` or contain fenced rules;
* scalars: ints, bare strings, ``true``/``false``;
* ``tags`` travels as a JSON array on one line (JSON is stdlib and escapes anything);
* any string containing ``:``, ``#``, quotes or newlines is written with
  ``json.dumps`` — ``json.loads`` reads it back exactly.

Round-trip contract (tested): ``parse(format(meta))`` == meta, and the body is returned
byte-for-byte.
"""

from __future__ import annotations

import json
import re
from typing import Any

FENCE = "---"
_NEEDS_QUOTING = re.compile(r"[:#'\"\n\[\]{}]")


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, ensure_ascii=False)
    text = str(value)
    if _NEEDS_QUOTING.search(text) or text != text.strip():
        return json.dumps(text, ensure_ascii=False)
    return text or '""'


def format_header(meta: dict[str, Any]) -> str:
    """The ``---`` … ``---`` block for a note's metadata (order preserved, None dropped)."""
    lines = [FENCE]
    for key, value in meta.items():
        if value is None or value == []:
            continue
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", str(key)):
            raise ValueError(f"unsupported frontmatter key: {key!r}")
        lines.append(f"{key}: {_scalar(value)}")
    lines.append(FENCE)
    return "\n".join(lines)


def _decode(value: str) -> Any:
    value = value.strip()
    if not value:
        return ""
    if value.startswith("[") or value.startswith("{"):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, (list, dict)) else value
        except ValueError:
            return value
    if value.startswith('"') or value.startswith("'"):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, str) else value
        except ValueError:
            return value[1:-1] if len(value) >= 2 else value
    if value == "true":
        return True
    if value == "false":
        return False
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def parse_header(text: str) -> tuple[dict[str, Any], str]:
    """Split a shared-note file into its metadata and the raw body.

    Raises ``ValueError`` when the opening fence is missing or the file ends inside
    the header; the body (everything after the closing fence, byte-for-byte, minus the
    single newline that follows it) is always what a human would have written.
    """
    if text.startswith("﻿"):
        text = text[1:]  # a Windows editor's BOM must not hide the fence
    if not text.startswith(FENCE):
        raise ValueError("no frontmatter: the file must start with ---")
    body_start = text.index("\n")
    end = text.find(f"\n{FENCE}", body_start)
    if end < 0:
        raise ValueError("unterminated frontmatter: no closing ---")
    header = text[body_start + 1 : end]
    meta: dict[str, Any] = {}
    for line in header.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError(f"bad frontmatter line: {line!r}")
        key, _, value = line.partition(":")
        meta[key.strip()] = _decode(value)
    body = text[end + 1 + len(FENCE) + 1 :]  # after "\n---\n"
    return meta, body


__all__ = ["format_header", "parse_header"]
