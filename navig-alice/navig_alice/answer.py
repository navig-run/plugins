"""Render a core Answer envelope as a Yandex Dialogs (Alice) response.

The core NAVIG Reflex / ``navig ask --json`` answers with the shared wire shape
(``speech``, ``display_text``, ``table``, ``json``, ``directives``, ``suggestions``,
``ok``, ``data``, ``plan``). This plugin is **standalone** (installed with only
``navig-sdk``), so it cannot import ``core/navig/ui/answer.py``; it renders the
JSON mapping instead. ``tests/test_answer.py`` pins every field mapping.

Mapping (documented in ``navig_alice/protocol.py``):

* ``speech`` → ``tts`` (SSML-like string, neutralised + trimmed to 1024)
* ``display_text`` → ``text`` (always present; the protocol requires it)
* ``suggestions`` → ``buttons`` (≤ 5, title ≤ 64 characters)
* ``directives`` → the response ``directives`` **object** (the protocol wants an
  object, not a list; NAVIG's native actions ride under ``items`` because Yandex
  has no generic passthrough)
* ``plan`` → ``session_state.plan`` and ``end_session: false``: the turn ends with
  a confirmation token, not with an executed action.

No LLM is involved anywhere in rendering.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from navig_alice import protocol


def _text(value: Any) -> str:
    return str(value or "").strip()


def _strings(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item or "").strip()]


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
    keeps its existing fixed dispatch.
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


def directives_object(value: Any) -> dict[str, Any] | None:
    """Answer directives (a list) → the Dialogs ``directives`` object."""
    if isinstance(value, Mapping):
        return dict(value) or None
    if not isinstance(value, (list, tuple)):
        return None
    items = [dict(item) for item in value if isinstance(item, Mapping)]
    return {"items": items} if items else None


def missing_slot(answer: Mapping[str, Any] | None) -> str:
    """The slot the router still needs (``data.needs_slot`` or ``plan.needs_slot``)."""
    if not isinstance(answer, Mapping):
        return ""
    plan = plan_from_answer(answer) or {}
    data = answer.get("data")
    data = data if isinstance(data, Mapping) else {}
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


def answer_to_dialog(
    answer: Mapping[str, Any],
    *,
    session_state: dict[str, Any] | None = None,
    user_state_update: dict[str, Any] | None = None,
    analytics_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One Answer mapping → one complete Dialogs response envelope."""
    speech = _text(answer.get("speech"))
    display = _text(answer.get("display_text"))
    text = protocol.one_line(display or speech or "Готово.")
    tts = protocol.tts_from_text(speech or display or text)
    plan = plan_from_answer(answer)
    suggestions = _strings(answer.get("suggestions"))
    buttons = protocol.suggestions(*suggestions) if suggestions else None
    slot = missing_slot(answer)

    state = dict(session_state or {})
    if plan:
        token = str(plan.get("token") or "")
        state["plan"] = {
            "token": token,
            "tool": str(plan.get("tool") or ""),
            "destructive": bool(plan.get("destructive")),
        }
        if token:
            state["commit_token"] = token
    if slot:
        state["needs_slot"] = slot
    state.setdefault("ok", bool(answer.get("ok", True)))

    return protocol.response(
        text,
        tts=tts,
        # A plan keeps the session open so "yes" can confirm it; a clarifying
        # question keeps it open so the next utterance can name the device.
        end_session=plan is None and not slot,
        buttons=buttons,
        directives=directives_object(answer.get("directives")),
        session_state=state or None,
        user_state_update=user_state_update,
        analytics_data=analytics_data,
    )


__all__ = [
    "answer_from_payload",
    "answer_to_dialog",
    "directives_object",
    "missing_slot",
    "needs_clarification",
    "plan_from_answer",
]
