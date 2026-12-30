"""Pure helpers — no browser, no I/O, so the rules are testable without the app.

The answer text that lands here comes out of a DOM walk: real line breaks survive (so
lists and code blocks stay readable) but it also carries the renderer's own whitespace
quirks. Everything an agent reads is normalised here once, so an answer costs the same
tokens whether it arrived as a one-liner or a bulleted report.
"""

from __future__ import annotations

import re
from typing import Any

_TRAILING_SPACE = re.compile(r"[ \t]+$", re.MULTILINE)
_BLANK_RUN = re.compile(r"\n{3,}")
_SPACES = re.compile(r"[ \t]{2,}")

#: Chrome's replacement character for glyphs the renderer could not draw.
_MOJIBAKE = "\ufffd"


def clean_text(text: str) -> str:
    """Trim, drop trailing whitespace per line, collapse blank-line runs to one."""
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _TRAILING_SPACE.sub("", cleaned)
    cleaned = _BLANK_RUN.sub("\n\n", cleaned)
    return cleaned.strip()


def one_line(text: str, limit: int = 200) -> str:
    """A single trimmed line, for tables and logs."""
    flat = _SPACES.sub(" ", (text or "").replace("\n", " ")).strip()
    return flat if len(flat) <= limit else flat[: max(0, limit - 1)].rstrip() + "…"


def is_mojibake(text: str) -> bool:
    """Does this text carry unrenderable glyphs (the app draws some languages as ``?``)?"""
    return _MOJIBAKE in (text or "")


def model_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalise menu items into ``{label, detail, current, gated}``.

    ``gated`` is the menu's own signal: a selectable model is a ``menuitemradio``; a
    ``menuitem`` opens a submenu (a paid tier you have not got), so it cannot be chosen.
    """
    rows: list[dict[str, Any]] = []
    for item in items or []:
        label = clean_text(str(item.get("label") or ""))
        if not label:
            continue
        rows.append(
            {
                "label": label,
                "detail": clean_text(str(item.get("detail") or "")),
                "current": bool(item.get("current")),
                "gated": item.get("role") != "menuitemradio",
            }
        )
    return rows


def find_model(rows: list[dict[str, Any]], wanted: str) -> dict[str, Any] | None:
    """Resolve a model the operator named to one row: exact, then prefix, then substring.

    Case- and space-insensitive: ``gpt-6.1 sol``, ``GPT-6.1 Sol`` and ``gpt 6.1 sol`` all
    find the same entry, because retyping punctuation perfectly is not a reasonable ask.
    """
    want = _key(wanted)
    if not want:
        return None
    for match in (
        lambda r: _key(r["label"]) == want,
        lambda r: _key(r["label"]).startswith(want),
        lambda r: want in _key(r["label"]),
    ):
        for row in rows:
            if match(row):
                return row
    return None


def current_model(rows: list[dict[str, Any]]) -> str:
    """The label the menu marks as selected (empty when the menu is not on screen)."""
    for row in rows:
        if row.get("current"):
            return str(row["label"])
    return ""


def _key(text: str) -> str:
    return re.sub(r"[\s\-_.,]+", "", str(text or "").lower())


def answer_payload(
    *,
    question: str,
    answer: str,
    sources: list[str],
    model: str = "",
    thread: str = "",
    elapsed: float = 0.0,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The one shape an agent consumes, whether it came from the CLI or an MCP tool."""
    payload: dict[str, Any] = {
        "ok": True,
        "question": clean_text(question),
        "answer": clean_text(answer),
        "sources": list(dict.fromkeys(sources or [])),
        "model": model,
        "thread": thread,
        "elapsed_s": round(float(elapsed), 1),
        "chars": len(clean_text(answer)),
    }
    if not payload["answer"]:
        payload["ok"] = False
        payload["error"] = "the answer was empty — the app may still be researching"
    if extra:
        payload.update(extra)
    return payload
