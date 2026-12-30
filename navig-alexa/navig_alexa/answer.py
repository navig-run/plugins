"""Render a core Answer envelope as an Alexa response.

The core NAVIG Reflex / ``navig ask --json`` answers with the shared wire shape
(``speech``, ``display_text``, ``table``, ``json``, ``directives``, ``suggestions``,
``ok``, ``data``, ``plan``). This plugin is **standalone** (installed with only
``navig-sdk``), so it cannot import ``core/navig/ui/answer.py``; it renders the
JSON mapping instead. ``tests/test_answer.py`` pins every field mapping.

Mapping:

* ``speech`` → SSML (escaped + trimmed to Alexa's cap by :mod:`navig_alexa.responses`)
* ``display_text`` → a Simple card's content (``data.title`` or "NAVIG" as the title)
* ``suggestions[0]`` → the reprompt (the session stays open so it is usable)
* ``directives`` → ``response.directives`` (Alexa's own directive objects)
* ``plan`` → ``shouldEndSession: false``: the turn ends with a confirmation token,
  not with an executed action.

No LLM is involved anywhere in rendering.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from navig_alexa import responses

#: The card title when the Answer does not name one.
DEFAULT_TITLE = "NAVIG"


def _text(value: Any) -> str:
    return str(value or "").strip()


def _strings(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item or "").strip()]


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def plan_from_answer(answer: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The plan metadata of an Answer (``answer["plan"]`` or ``data["plan"]``)."""
    if not isinstance(answer, Mapping):
        return None
    plan = answer.get("plan")
    if isinstance(plan, Mapping):
        return dict(plan)
    data = answer.get("data")
    if isinstance(data, Mapping) and isinstance(data.get("plan"), Mapping):
        return dict(data["plan"])
    return None


def answer_from_payload(payload: Any) -> dict[str, Any] | None:
    """The Answer mapping inside a ``navig ask --json`` payload, or ``None``.

    An old ``navig ask`` (pre-Reflex) writes prose to stdout — no JSON, or JSON
    without the Answer keys — and that is reported as "no Answer" so the caller
    keeps its existing dispatch path.
    """
    if not isinstance(payload, Mapping):
        return None
    answer: Any = payload.get("answer")
    if not isinstance(answer, Mapping):
        data = payload.get("data")
        if isinstance(data, Mapping) and isinstance(data.get("answer"), Mapping):
            answer = data["answer"]
    if isinstance(answer, Mapping):
        payload = answer
    # A bare error envelope (``{"ok": false, "error": ...}``) is not an Answer: it
    # must carry at least one content channel, so a core refusal stays on the
    # fallback path instead of rendering an empty response.
    if not any(key in payload for key in ("speech", "display_text", "plan", "directives")):
        return None
    return dict(payload)


def missing_slot(answer: Mapping[str, Any] | None) -> str:
    """The slot the router still needs (``data.needs_slot`` or ``plan.needs_slot``)."""
    if not isinstance(answer, Mapping):
        return ""
    plan = plan_from_answer(answer) or {}
    data = _mapping(answer.get("data"))
    return str(data.get("needs_slot") or plan.get("needs_slot") or "")


def needs_clarification(answer: Mapping[str, Any] | None) -> bool:
    """Is this Answer a clarifying question rather than a matched tool plan?

    The router's slot Answer carries **no plan/tool**: it sets
    ``data.needs_slot`` (+ ``data.candidates``) and ``suggestions`` (the candidate
    labels). The surface must speak that question — it is a successful answer, not
    a non-match, so the legacy provider chain must not run. A plan-less Answer with
    candidate ``suggestions`` counts too (the router may omit the slot name).
    """
    if not isinstance(answer, Mapping):
        return False
    plan = plan_from_answer(answer) or {}
    if str(plan.get("tool") or ""):
        return False
    return bool(missing_slot(answer) or _strings(answer.get("suggestions")))


def answer_to_response(answer: Mapping[str, Any]) -> dict[str, Any]:
    """One Answer mapping → one complete Alexa response envelope."""
    speech = _text(answer.get("speech"))
    display = _text(answer.get("display_text")) or speech
    suggestions = _strings(answer.get("suggestions"))
    plan = plan_from_answer(answer)
    directives = [
        dict(item) for item in (answer.get("directives") or []) if isinstance(item, Mapping)
    ]
    data = _mapping(answer.get("data"))
    title = _text(data.get("title")) or DEFAULT_TITLE

    spoken = speech or display or "Okay."
    # Only a *missing-slot* Answer re-asks itself; a normal answer with follow-up
    # suggestions keeps the first suggestion as its reprompt.
    if missing_slot(answer):
        reprompt = speech or display or spoken
    else:
        reprompt = suggestions[0] if suggestions else None
    # A plan keeps the session open so "yes" can confirm it; a reprompt is only
    # useful when the session stays open either.
    should_end_session = plan is None and reprompt is None

    card = responses.card(title, display or spoken)
    return responses.response(
        spoken,
        reprompt=reprompt,
        should_end_session=should_end_session,
        simple_card=card,
        directives=directives or None,
    )


__all__ = [
    "DEFAULT_TITLE",
    "answer_from_payload",
    "answer_to_response",
    "missing_slot",
    "needs_clarification",
    "plan_from_answer",
]
