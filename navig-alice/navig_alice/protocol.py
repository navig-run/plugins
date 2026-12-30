"""The public Yandex Dialogs protocol: parse one request, build one response.

Everything here follows the public Yandex Dialogs documentation — the general dialogs
protocol, the ``SimpleUtterance`` / ``ButtonPressed`` request bodies and the response
format. No internal Yandex source was used or copied.

* request format — https://yandex.ru/dev/dialogs/alice/doc/ru/request
* SimpleUtterance — https://yandex.ru/dev/dialogs/alice/doc/ru/request-simpleutterance
* ButtonPressed — https://yandex.ru/dev/dialogs/alice/doc/ru/request-buttonpressed
* response format — https://yandex.ru/dev/dialogs/alice/doc/ru/response

Response shape, as verified against the docs on 2026-10-21::

    {"version": "1.0",
     "response": {"text": "…", "tts": "…", "end_session": false,
                  "buttons": [{"title": "…", "payload": {}, "hide": true}],
                  "card": {"…"}, "directives": {}},
     "session_state": {"…"},
     "user_state_update": {"…"},
     "application_state": {"…"},
     "analytics": {"events": [{"name": "…", "value": {"…": "…"}}]}}

Note on naming: the *state* fields in the response are ``session_state``,
``user_state_update`` and ``application_state``. The incoming request carries ``state:
{session, user, application}``. Some third-party write-ups call the response field
``user_state``; the official contract is ``user_state_update`` and that is what this
module emits (``validate_response`` accepts either when reading).

Hard limits enforced here (from the docs): ``text``/``tts`` ≤ 1024 characters, button
``title`` ≤ 64 characters, button ``payload`` ≤ 4096 bytes, and the answer must arrive
within 4.5 s of the request.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable

VERSION = "1.0"

MAX_TEXT_CHARS = 1024
MAX_TTS_CHARS = 1024
MAX_BUTTON_TITLE = 64
MAX_BUTTONS = 5
MAX_PAYLOAD_BYTES = 4096
MAX_ANALYTICS_EVENTS = 20

#: ``request.type`` values this skill understands. Anything else is a protocol error.
REQUEST_TYPES = frozenset({"SimpleUtterance", "ButtonPressed", "Show.Pull"})

#: Dialogs sends ``original_utterance == "ping"`` as a moderation liveness check.
PING = "ping"


class ProtocolError(ValueError):
    """The body is not a Yandex Dialogs request. The HTTP layer answers 400."""

    def __init__(self, message: str, *, field_name: str = "") -> None:
        super().__init__(message)
        self.field_name = field_name


def one_line(text: object, limit: int | None = None) -> str:
    """Collapse whitespace; optionally trim at a word boundary with an ellipsis."""
    body = " ".join(str(text or "").split())
    return truncate(body, limit) if limit is not None else body


def truncate(text: object, limit: int) -> str:
    """Trim *text* to at most *limit* characters, preferring a word boundary."""
    body = str(text or "")
    if len(body) <= limit:
        return body
    cut = body[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    else:
        cut = body[: max(0, limit - 1)]
    return cut.rstrip(" ,;:") + "…"


def tts_from_text(text: object, limit: int = MAX_TTS_CHARS) -> str:
    """Plain text → a safe TTS string.

    Yandex's TTS field is SSML-like: an unbalanced ``<``/``&`` makes the phrase
    invalid, so markup characters are neutralised. We never add stress marks or tags;
    a spoken sentence is passed through otherwise unchanged.
    """
    body = one_line(text)
    body = body.replace("<", "").replace(">", "").replace("&", " ")
    return truncate(" ".join(body.split()), limit)


@dataclass(frozen=True)
class DialogsRequest:
    """One parsed Yandex Dialogs request. Read-only; the raw body is kept for debugging."""

    type: str
    command: str = ""
    original_utterance: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    session: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    nlu: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    # ── convenience accessors (all tolerate a missing/odd field) ────────────

    @property
    def new_session(self) -> bool:
        return bool(self.session.get("new"))

    @property
    def skill_id(self) -> str:
        value = self.session.get("skill_id")
        return value.strip() if isinstance(value, str) else ""

    @property
    def session_id(self) -> str:
        value = self.session.get("session_id")
        return value.strip() if isinstance(value, str) else ""

    @property
    def message_id(self) -> int:
        value = self.session.get("message_id")
        return value if isinstance(value, int) else 0

    @property
    def user_id(self) -> str:
        user = self.session.get("user")
        if isinstance(user, dict):
            value = user.get("user_id")
            if isinstance(value, str) and value.strip():
                return value.strip()
        for key in ("user_id",):
            value = self.session.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    @property
    def access_token(self) -> str:
        """The OAuth token Dialogs delivers for an account-linked skill (if any)."""
        user = self.session.get("user")
        if isinstance(user, dict):
            value = user.get("access_token")
            if isinstance(value, str):
                return value.strip()
        return ""

    @property
    def application_id(self) -> str:
        application = self.session.get("application")
        if isinstance(application, dict):
            value = application.get("application_id")
            if isinstance(value, str):
                return value.strip()
        return ""

    @property
    def locale(self) -> str:
        value = self.meta.get("locale")
        return value.strip() if isinstance(value, str) else ""

    @property
    def timezone(self) -> str:
        value = self.meta.get("timezone")
        return value.strip() if isinstance(value, str) else ""

    @property
    def interfaces(self) -> tuple[str, ...]:
        interfaces = self.meta.get("interfaces")
        if not isinstance(interfaces, dict):
            return ()
        return tuple(str(name) for name in interfaces)

    @property
    def has_screen(self) -> bool:
        return "screen" in self.interfaces

    @property
    def tokens(self) -> tuple[str, ...]:
        tokens = self.nlu.get("tokens")
        if not isinstance(tokens, list):
            return ()
        return tuple(str(token) for token in tokens if isinstance(token, (str, int, float)))

    @property
    def is_ping(self) -> bool:
        """Dialogs' moderation health probe: a request whose utterance is ``ping``."""
        return self.original_utterance.strip().lower() == PING or self.command.strip() == PING

    @property
    def text(self) -> str:
        """What the user said, preferring the un-normalised utterance."""
        return self.original_utterance.strip() or self.command.strip()

    @property
    def session_state(self) -> dict[str, Any]:
        return _state_section(self.state, "session")

    @property
    def user_state(self) -> dict[str, Any]:
        return _state_section(self.state, "user")


def _state_section(state: dict[str, Any], name: str) -> dict[str, Any]:
    section = state.get(name)
    return dict(section) if isinstance(section, dict) else {}


def _payload_object(value: Any) -> dict[str, Any]:
    """Normalise ``request.payload``: an object, or a JSON string of one (both exist)."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            decoded = json.loads(value)
        except ValueError:
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}


def _string(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def parse_request(raw: object) -> DialogsRequest:
    """Validate and parse one Dialogs request body.

    Raises :class:`ProtocolError` for a body that cannot be a Dialogs request. Missing
    optional sections (``meta``, ``state``, ``nlu``) are tolerated: a hand-written test
    request and a real Alice request should both work.
    """
    if not isinstance(raw, dict):
        raise ProtocolError("request body must be a JSON object")
    request = raw.get("request")
    if not isinstance(request, dict):
        raise ProtocolError("missing request object", field_name="request")
    request_type = _string(request.get("type"))
    if not request_type:
        raise ProtocolError("missing request.type", field_name="request.type")
    if request_type not in REQUEST_TYPES:
        raise ProtocolError(
            f"unsupported request.type {request_type!r}",
            field_name="request.type",
        )
    session = _dict(raw.get("session"))
    nlu = _dict(request.get("nlu"))
    return DialogsRequest(
        type=request_type,
        command=_string(request.get("command")),
        original_utterance=_string(request.get("original_utterance")),
        payload=_payload_object(request.get("payload")),
        session=session,
        state=_dict(raw.get("state")),
        meta=_dict(raw.get("meta")),
        nlu={
            "tokens": _list(nlu.get("tokens")),
            "entities": _list(nlu.get("entities")),
            "intents": _dict(nlu.get("intents")),
        },
        raw=raw,
    )


# ── response builders ────────────────────────────────────────────────────────


def _json_size(payload: Any) -> int:
    try:
        return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return MAX_PAYLOAD_BYTES + 1


def button(
    title: object,
    *,
    payload: dict[str, Any] | None = None,
    url: str = "",
    hide: bool = True,
) -> dict[str, Any]:
    """One response button.

    A button without a ``url`` sends its text back as the next utterance, and with a
    ``payload`` the request arrives as ``ButtonPressed``. ``hide`` (default true) is
    right for suggestion chips — the button disappears after the next phrase.
    """
    item: dict[str, Any] = {"title": truncate(one_line(title), MAX_BUTTON_TITLE)}
    if payload is not None:
        item["payload"] = payload
    if url:
        item["url"] = str(url)[:1024]
    item["hide"] = bool(hide)
    return item


def suggestions(*titles: str) -> list[dict[str, Any]]:
    """Plain suggestion buttons: pressing one sends its title as the next command."""
    return [button(title) for title in titles if str(title or "").strip()]


def normalise_buttons(buttons: Iterable[Any] | None) -> list[dict[str, Any]]:
    """Sanitise a button list: valid titles, JSON buttons only, bounded count and size."""
    out: list[dict[str, Any]] = []
    for item in buttons or []:
        if len(out) >= MAX_BUTTONS:
            break
        if not isinstance(item, dict):
            continue
        title = truncate(one_line(item.get("title")), MAX_BUTTON_TITLE)
        if not title:
            continue
        clean: dict[str, Any] = {"title": title}
        payload = item.get("payload")
        if isinstance(payload, dict) and _json_size(payload) <= MAX_PAYLOAD_BYTES:
            clean["payload"] = payload
        url = item.get("url")
        if isinstance(url, str) and url.strip():
            clean["url"] = url.strip()[:1024]
        clean["hide"] = bool(item.get("hide", True))
        out.append(clean)
    return out


def analytics_event(name: object, value: dict[str, Any] | None = None) -> dict[str, Any]:
    """One AppMetrica event for the ``analytics`` section of the response."""
    event: dict[str, Any] = {"name": one_line(name, 100)}
    if value:
        event["value"] = value
    return event


def analytics(*events: dict[str, Any]) -> dict[str, Any]:
    """The ``analytics`` response section: up to :data:`MAX_ANALYTICS_EVENTS` events."""
    kept = [event for event in events if isinstance(event, dict) and event.get("name")]
    return {"events": kept[:MAX_ANALYTICS_EVENTS]}


def response(
    text: str = "",
    *,
    tts: str | None = None,
    end_session: bool = True,
    buttons: Iterable[Any] | None = None,
    card: dict[str, Any] | None = None,
    directives: dict[str, Any] | None = None,
    session_state: dict[str, Any] | None = None,
    user_state_update: dict[str, Any] | None = None,
    application_state: dict[str, Any] | None = None,
    analytics_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A complete Dialogs response envelope.

    ``text`` and ``tts`` are truncated to the documented 1024-character limit; ``text``
    is always present (the protocol requires it), while ``tts`` is added when given.
    State and analytics sections are included only when provided, because each one has
    side effects on Yandex's side.
    """
    body: dict[str, Any] = {
        "text": truncate(one_line(text), MAX_TEXT_CHARS),
        "end_session": bool(end_session),
    }
    if tts:
        body["tts"] = truncate(one_line(tts), MAX_TTS_CHARS)
    normalised = normalise_buttons(buttons)
    if normalised:
        body["buttons"] = normalised
    if isinstance(card, dict) and card:
        body["card"] = card
    if isinstance(directives, dict) and directives:
        body["directives"] = directives
    envelope: dict[str, Any] = {"version": VERSION, "response": body}
    if isinstance(session_state, dict) and session_state:
        envelope["session_state"] = session_state
    if isinstance(user_state_update, dict) and user_state_update:
        envelope["user_state_update"] = user_state_update
    if isinstance(application_state, dict) and application_state:
        envelope["application_state"] = application_state
    if isinstance(analytics_data, dict) and analytics_data.get("events"):
        envelope["analytics"] = analytics_data
    return envelope


def validate_response(payload: object) -> list[str]:
    """Check a response envelope against the documented contract.

    Returns a list of human-readable problems (empty means valid). Used by the tests and
    by ``navig alice test`` so a malformed builder can never ship silently.
    """
    problems: list[str] = []
    if not isinstance(payload, dict):
        return ["response must be a JSON object"]
    if payload.get("version") != VERSION:
        problems.append(f"version must be {VERSION!r}")
    body = payload.get("response")
    if not isinstance(body, dict):
        return problems + ["response must be an object"]
    text = body.get("text")
    if not isinstance(text, str):
        problems.append("response.text must be a string")
    elif len(text) > MAX_TEXT_CHARS:
        problems.append("response.text exceeds 1024 characters")
    tts = body.get("tts")
    if tts is not None:
        if not isinstance(tts, str):
            problems.append("response.tts must be a string")
        elif len(tts) > MAX_TTS_CHARS:
            problems.append("response.tts exceeds 1024 characters")
    if not isinstance(body.get("end_session"), bool):
        problems.append("response.end_session must be a boolean")
    buttons = body.get("buttons")
    if buttons is not None:
        if not isinstance(buttons, list):
            problems.append("response.buttons must be a list")
        else:
            for index, item in enumerate(buttons):
                if not isinstance(item, dict):
                    problems.append(f"button {index} must be an object")
                    continue
                title = item.get("title")
                if not isinstance(title, str) or not title:
                    problems.append(f"button {index} needs a title")
                elif len(title) > MAX_BUTTON_TITLE:
                    problems.append(f"button {index} title exceeds 64 characters")
                if "payload" in item and _json_size(item["payload"]) > MAX_PAYLOAD_BYTES:
                    problems.append(f"button {index} payload exceeds 4096 bytes")
    for key in ("card", "directives"):
        value = body.get(key)
        if value is not None and not isinstance(value, dict):
            problems.append(f"response.{key} must be an object")
    for key in ("session_state", "user_state_update", "user_state", "application_state"):
        value = payload.get(key)
        if value is not None and not isinstance(value, dict):
            problems.append(f"{key} must be an object")
    events = payload.get("analytics")
    if events is not None:
        if not isinstance(events, dict):
            problems.append("analytics must be an object")
        elif not isinstance(events.get("events", []), list):
            problems.append("analytics.events must be a list")
        else:
            for index, event in enumerate(events.get("events", [])):
                if not isinstance(event, dict) or not isinstance(event.get("name"), str):
                    problems.append(f"analytics event {index} needs a name")
    return problems
