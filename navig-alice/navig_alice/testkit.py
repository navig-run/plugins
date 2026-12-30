"""Build local Yandex Dialogs requests for ``navig alice test`` and the test suite.

These are the same envelopes Yandex Dialogs posts to ``/alice``, minus the network: the
``test`` command exercises intent routing, not the HTTP layer (which the server tests
cover directly). Field names follow the public request format:
https://yandex.ru/dev/dialogs/alice/doc/ru/request
"""

from __future__ import annotations

import uuid
from typing import Any, Iterable

LOCAL_SKILL_ID = "00000000-0000-0000-0000-000000000000"
LOCAL_USER_ID = "local-alice-test-user"
LOCAL_APPLICATION_ID = "local-alice-test-app"
LOCAL_SESSION_ID = "local-alice-test-session"


def _tokens(command: str) -> list[str]:
    return [token for token in str(command or "").split() if token]


def build_request(
    command: str,
    *,
    original_utterance: str | None = None,
    request_type: str = "SimpleUtterance",
    payload: dict[str, Any] | None = None,
    new_session: bool = True,
    session_id: str = LOCAL_SESSION_ID,
    message_id: int = 0,
    skill_id: str = LOCAL_SKILL_ID,
    user_id: str = LOCAL_USER_ID,
    application_id: str = LOCAL_APPLICATION_ID,
    access_token: str = "",
    locale: str = "ru-RU",
    timezone: str = "Europe/Moscow",
    interfaces: Iterable[str] = ("screen", "audio_player"),
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One Dialogs request body carrying *command*."""
    utterance = str(original_utterance if original_utterance is not None else command)
    user: dict[str, Any] = {"user_id": user_id}
    if access_token:
        user["access_token"] = access_token
    request: dict[str, Any] = {
        "type": request_type,
        "command": str(command),
        "original_utterance": utterance,
        "markup": {},
        "payload": dict(payload or {}),
        "nlu": {"tokens": _tokens(utterance), "entities": [], "intents": {}},
    }
    return {
        "meta": {
            "locale": locale,
            "timezone": timezone,
            "client_id": "local/test",
            "interfaces": {name: {} for name in interfaces},
        },
        "request": request,
        "session": {
            "message_id": int(message_id),
            "session_id": session_id,
            "skill_id": skill_id,
            "user": user,
            "application": {"application_id": application_id},
            "new": bool(new_session),
        },
        "state": dict(state or {}),
        "version": "1.0",
    }


def build_button_request(
    payload: dict[str, Any],
    *,
    command: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    """A ``ButtonPressed`` request — what Dialogs sends for a button with a payload."""
    return build_request(command, request_type="ButtonPressed", payload=payload, **kwargs)


def build_ping_request(**kwargs: Any) -> dict[str, Any]:
    """Dialogs' moderation probe: ``original_utterance == "ping"``."""
    kwargs.setdefault("original_utterance", "ping")
    return build_request("ping", **kwargs)


def new_session_id() -> str:
    """A unique session id, for tests that need several independent sessions."""
    return f"local-alice-{uuid.uuid4()}"
