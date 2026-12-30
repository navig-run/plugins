"""Author a proposal deck from a prompt — the plugin's single model call.

One ``llm_generate`` through NAVIG's own router (no parallel provider code),
cached by prompt hash so re-rendering the same proposal never re-bills. The
renderer only ever sees the validated presentation model, so it stays
provider-independent.

When NAVIG or a provider is missing, the failure says how to proceed without a
model: author ``presentation.json`` by hand (the session-debrief skill carries
the schema) and pass ``--presentation``.
"""

from __future__ import annotations

import hashlib
import logging
from importlib import resources

from navig_debrief.facts import DebriefError
from navig_debrief.presentation import (
    Presentation,
    presentation_from_raw,
    presentation_to_raw,
)

_log = logging.getLogger(__name__)
_CACHE_TTL = 14 * 24 * 3600  # proposals are stable — same prompt, same deck

_MANUAL = (
    "author presentation.json yourself — the session-debrief skill has the "
    "schema — then run: navig debrief --plan --presentation presentation.json"
)


def _instruction() -> str:
    """The authoring prompt from the plugin's prompt assets (never inlined)."""
    text = (
        resources.files("navig_debrief")
        .joinpath("prompts", "debrief-plan.md")
        .read_text(encoding="utf-8")
    )
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            text = parts[2].lstrip()
    return text


def _cache_key(ask: str) -> str:
    return f"debrief-plan-{hashlib.sha256(ask.encode('utf-8')).hexdigest()[:16]}.json"


def author_plan(prompt: str) -> Presentation:
    """Turn proposal text into a validated plan-mode presentation."""
    ask = " ".join(str(prompt).split())
    if not ask:
        raise DebriefError(
            "empty proposal — pass the text as the argument or pipe it on stdin"
        )
    key = _cache_key(ask)
    try:
        from navig.cache_store import read_json_cache

        cached = read_json_cache(key, ttl_seconds=_CACHE_TTL)
        if cached.hit and isinstance(cached.data, dict):
            raw = dict(cached.data)
            raw["mode"] = "plan"  # a cached deck can never claim completion
            return presentation_from_raw(raw)
    except Exception:  # noqa: BLE001 — a broken cache must not block authoring
        _log.debug("debrief plan cache unusable", exc_info=True)

    try:
        from navig.llm.generate import llm_generate
        from navig.tools import extract_json
    except ImportError as exc:
        raise DebriefError(
            f"plan authoring needs NAVIG installed ({exc}); {_MANUAL}"
        ) from exc

    instruction = _instruction().replace("{{prompt}}", ask)
    try:
        text = llm_generate(
            [{"role": "user", "content": instruction}],
            temperature=0.4,
            max_tokens=6000,
        )
    except Exception as exc:  # noqa: BLE001 — provider failures are user-facing
        raise DebriefError(
            f"plan authoring failed: {exc}. {_MANUAL.capitalize()}"
        ) from exc

    raw = extract_json(text)
    if not isinstance(raw, dict):
        raise DebriefError(
            f"the model did not return a presentation object; {_MANUAL}"
        )
    raw["mode"] = "plan"  # the request was a proposal — enforce it over the model
    deck = presentation_from_raw(raw)
    try:
        from navig.cache_store import write_json_cache

        write_json_cache(key, presentation_to_raw(deck))
    except Exception:  # noqa: BLE001 — best-effort cache
        _log.debug("debrief plan cache write failed", exc_info=True)
    return deck
