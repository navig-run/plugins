"""The navig core helpers this plugin uses that are newer than its declared floor.

navig-cabinet declares ``navig>=3.25.0`` — the core on PyPI. A few helpers it uses landed
in core after that release. Importing them directly would make the plugin's floor a false
claim: installed next to navig 3.25.0 it would raise ImportError the first time the
feature ran (`scripts/check_plugin_core_floor.py` measures exactly that).

So each is imported here, guarded by ``except ImportError``, with a fallback that either
does the same job (the pure helpers are copied, behaviour-identical) or reports plainly
that the feature needs a newer navig core. Nothing degrades silently. When the floor is
raised past the release that contains them, this module can shrink to plain re-exports.
"""

from __future__ import annotations

import html
import os
from pathlib import Path
from typing import Any

NEWER_CORE = "a newer navig core than 3.25.0 (pip install -U navig)"

# ── paths: resolve what the operator TYPED against where they typed it ──────────
try:
    from navig.platform.paths import resolve_user_path
except ImportError:  # navig <= 3.25.0 — copied from core, same behaviour

    def resolve_user_path(given: Path | str) -> Path:
        """Absolute as given; relative anchored to the directory navig was run from.

        navig chdirs into the active space before a command runs and stashes the real
        invocation directory in ``NAVIG_INVOCATION_CWD``; resolving against the process
        cwd would silently answer a different folder.
        """
        p = Path(given).expanduser()
        if p.is_absolute():
            return p.resolve()
        raw = os.environ.get("NAVIG_INVOCATION_CWD")
        origin = Path(raw) if raw and Path(raw).is_dir() else Path.cwd()
        return (origin / p).resolve()


# ── config coercion ─────────────────────────────────────────────────────────
try:
    from navig.core.coerce import coerce_int
except ImportError:  # navig <= 3.25.0 — same contract as core's

    def coerce_int(value: Any, default: int, *, minimum: int | None = None) -> int:
        """A config value as an int (``navig config set`` stores strings), else *default*."""
        if isinstance(value, bool):
            return default
        try:
            n = int(str(value).strip()) if value is not None else default
        except (TypeError, ValueError):
            n = default
        return max(n, minimum) if minimum is not None else n


# ── Telegram notify (paperwork --send) ──────────────────────────────────────
# Looked up on every call, like the direct lazy imports they replace: a test (or a
# caller) that patches navig.messaging.notify_operator must still be the one used.


def notify_available() -> bool:
    try:
        import navig.messaging.notify_operator  # noqa: F401
    except ImportError:
        return False
    return True


def notify_operator(text: str, *, card: Any = None, kind: str | None = None) -> bool:
    """Tell the operator; False when it did not arrive — including on a core that
    predates the notifier, so ``--send`` reports "not sent" instead of raising.

    ``kind`` (a notification type) makes it a NAVIG message on a core that has the
    Feed: recorded in NAVIG OS and sent to Telegram only while that type's switch
    is on. ``card`` (a rich card) rides along where the core knows it. An older
    core drops what it does not know, newest first, and the text still arrives.
    """
    try:
        from navig.messaging import notify_operator as _n
    except ImportError:
        return False
    attempts: list[dict[str, Any]] = []
    if kind and card is not None:
        attempts.append({"card": card, "kind": kind})
    if kind:
        attempts.append({"kind": kind})
    if card is not None:
        attempts.append({"card": card})
    attempts.append({})
    for extra in attempts:
        try:
            return _n.notify_operator(text, **extra)
        except TypeError:  # a core that predates this parameter
            continue
    return False


def tidy_scope(kind: str):
    """Record the sends inside for tomorrow's overnight chat tidy, as *kind* — or do
    nothing on a core that predates ``chat_tidy`` or its ``kind`` argument."""
    import contextlib

    try:
        from navig.telegram import chat_tidy
    except ImportError:
        return contextlib.nullcontext()
    try:
        return chat_tidy.routine(kind)
    except TypeError:
        return chat_tidy.routine()


def escape_html(text: str) -> str:
    try:
        from navig.messaging.notify_operator import escape_html as _esc
    except ImportError:
        return html.escape(str(text), quote=False)
    return _esc(text)


# ── the guarded LLM door (paperwork reply) ──────────────────────────────────


def llm_guard():
    """``navig.llm.guard``, or None when this core predates it."""
    try:
        from navig.llm import guard
    except ImportError:
        return None
    return guard
