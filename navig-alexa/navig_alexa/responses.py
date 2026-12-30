"""Alexa response builders — the one place that knows the response envelope.

Alexa's custom-skill response contract, as used here::

    {"version": "1.0",
     "response": {"outputSpeech": {"type": "SSML", "ssml": "<speak>…</speak>"},
                  "card": {"type": "Simple", "title": "…", "content": "…"},
                  "reprompt": {"outputSpeech": {…}},
                  "shouldEndSession": true}}

A ``CanFulfillIntentRequest`` gets a different envelope (``canFulfillIntent``, no
speech); a ``SessionEndedRequest`` gets an empty response. Speech is always plain
text in, escaped SSML out — callers never hand-build markup.
"""

from __future__ import annotations

from typing import Any

VERSION = "1.0"

#: Alexa caps SSML/card payloads at 8000 characters; stay comfortably inside it.
MAX_SPEECH_CHARS = 5600
MAX_CARD_CHARS = 7000

_SSML_ESCAPES = (
    ("&", "&amp;"),  # must be first
    ("<", "&lt;"),
    (">", "&gt;"),
    ('"', "&quot;"),
    ("'", "&apos;"),
)


def _one_line(text: str) -> str:
    """Collapse whitespace so a subprocess's multi-line output does not break speech."""
    return " ".join(str(text).split())


def truncate(text: str, limit: int = MAX_SPEECH_CHARS) -> str:
    """Trim *text* to *limit* characters at a word boundary, with an ellipsis."""
    if len(text) <= limit:
        return text
    cut = text[: max(0, limit - 1)]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:") + "…"


def _sentence(text: str) -> str:
    """Normalise plain text for speech: one line, and a full stop at the end."""
    body = _one_line(truncate(str(text)))
    if not body:
        return "Okay."
    if body[-1] not in ".!?":
        body += "."
    return body


def escape_ssml(text: str) -> str:
    """Escape the five characters that would otherwise change the SSML tree."""
    out = text
    for raw, escaped in _SSML_ESCAPES:
        out = out.replace(raw, escaped)
    return out


def speech_ssml(text: str) -> str:
    """A complete ``<speak>`` document for plain *text*."""
    return f"<speak>{escape_ssml(_sentence(text))}</speak>"


def output_speech(text: str) -> dict[str, str]:
    """The ``outputSpeech`` object for plain *text* (rendered as SSML)."""
    return {"type": "SSML", "ssml": speech_ssml(text)}


def card(title: str, content: str) -> dict[str, str]:
    """A Simple card — what the user sees in the Alexa app's activity history."""
    safe_title = _one_line(title)[:120] or "NAVIG"
    safe_content = _one_line(truncate(content, MAX_CARD_CHARS)) or safe_title
    return {"type": "Simple", "title": safe_title, "content": safe_content}


def response(
    text: str = "",
    *,
    reprompt: str | None = None,
    should_end_session: bool = True,
    simple_card: dict[str, str] | None = None,
    directives: list[dict[str, Any]] | None = None,
    session_attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A complete Alexa response envelope around *text*.

    An empty *text* produces an empty ``response`` object, which is what a
    ``SessionEndedRequest`` requires.
    """
    body: dict[str, Any] = {}
    if text:
        body["outputSpeech"] = output_speech(text)
    if simple_card is not None:
        body["card"] = simple_card
    if reprompt:
        body["reprompt"] = {"outputSpeech": output_speech(reprompt)}
    body["shouldEndSession"] = bool(should_end_session)
    if directives:
        body["directives"] = directives
    envelope: dict[str, Any] = {"version": VERSION, "response": body}
    if session_attributes:
        envelope["sessionAttributes"] = session_attributes
    return envelope


def ask(text: str, reprompt: str | None = None) -> dict[str, Any]:
    """A response that keeps the session open and tells Alexa what to say next."""
    prompt = reprompt or "What would you like me to do?"
    return response(text, reprompt=prompt, should_end_session=False)


def empty() -> dict[str, Any]:
    """The response to a ``SessionEndedRequest``: nothing to say."""
    return {"version": VERSION, "response": {}}


def can_fulfill_response(overall: str, slots: dict[str, dict[str, str]]) -> dict[str, Any]:
    """The ``CanFulfillIntent`` envelope.

    *overall* is ``YES``/``NO``/``MAYBE``; *slots* maps a slot name to its
    ``canUnderstand`` / ``canFulfill`` answers. No speech and no session fields —
    Amazon's contract for this request type.
    """
    return {
        "version": VERSION,
        "response": {
            "canFulfillIntent": {
                "canFulfill": overall.upper(),
                "slots": slots,
            }
        },
    }
