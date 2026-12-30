"""The close-out marker — the one completion signal the review accepts.

A card, a screenshot, a ledger row or a spoken claim is not a finished session: the session
itself must end its own reply with the exact final line ``SESSION CLOSED``. The parser is
deliberately strict (last non-blank line, case-sensitive, trailing whitespace only) because
the marker also appears in the instruction the conductor types — an unanchored search would
accept the prompt echo, a lowercase mention, or a "do NOT write SESSION CLOSED" sentence.
"""

from __future__ import annotations

CLOSE_MARKER = "SESSION CLOSED"


def final_nonblank_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def is_close_marker(text: str) -> bool:
    """True only when the last non-blank line is exactly ``SESSION CLOSED``.

    Trailing whitespace is ignored; a thin Markdown wrapper (``SESSION CLOSED``) is tolerated.
    Case, embedded mentions, quoted instructions and older turns are not.
    """
    line = final_nonblank_line(text)
    line = line.strip("`*_ ").strip()
    return line == CLOSE_MARKER
