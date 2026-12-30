"""Build local Alexa request bodies for ``navig alexa test`` and the test suite.

These are the same envelopes Alexa sends, minus the signature headers: the test
command exercises the intent handler, not the HTTPS verification layer (which
tests cover directly in ``tests/test_verify.py`` and ``tests/test_server.py``).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

LOCAL_APP_ID = "amzn1.ask.skill.local-test"
LOCAL_USER_ID = "amzn1.ask.account.local-test"
LOCAL_DEVICE_ID = "amzn1.ask.device.local-test"


def _request_id() -> str:
    return f"amzn1.echo-api.request.{uuid.uuid4()}"


def _timestamp(value: datetime | None) -> str:
    moment = value or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _envelope(request_type: str, application_id: str, locale: str, timestamp: str) -> dict[str, Any]:
    return {
        "version": "1.0",
        "session": {
            "new": True,
            "sessionId": f"amzn1.echo-api.session.{uuid.uuid4()}",
            "application": {"applicationId": application_id},
            "user": {"userId": LOCAL_USER_ID},
        },
        "context": {
            "System": {
                "application": {"applicationId": application_id},
                "user": {"userId": LOCAL_USER_ID},
                "device": {"deviceId": LOCAL_DEVICE_ID, "supportedInterfaces": {}},
            }
        },
        "request": {
            "type": request_type,
            "requestId": _request_id(),
            "timestamp": timestamp,
            "locale": locale,
        },
    }


def build_intent_request(
    intent_name: str,
    slots: dict[str, str] | None = None,
    *,
    application_id: str = LOCAL_APP_ID,
    locale: str = "en-US",
    timestamp: datetime | None = None,
) -> dict[str, Any]:
    """An ``IntentRequest`` with the given slots filled."""
    envelope = _envelope("IntentRequest", application_id, locale, _timestamp(timestamp))
    envelope["request"]["intent"] = {
        "name": intent_name,
        "confirmationStatus": "NONE",
        "slots": {
            name: {"name": name, "value": value, "confirmationStatus": "NONE"}
            for name, value in (slots or {}).items()
        },
    }
    return envelope


def build_launch_request(
    *,
    application_id: str = LOCAL_APP_ID,
    locale: str = "en-US",
    timestamp: datetime | None = None,
) -> dict[str, Any]:
    """A ``LaunchRequest`` (``Alexa, open NAVIG``)."""
    envelope = _envelope("LaunchRequest", application_id, locale, _timestamp(timestamp))
    envelope["request"]["reason"] = "USER_INITIATED"
    return envelope


def build_session_ended_request(
    *,
    application_id: str = LOCAL_APP_ID,
    locale: str = "en-US",
    timestamp: datetime | None = None,
) -> dict[str, Any]:
    """A ``SessionEndedRequest``."""
    envelope = _envelope("SessionEndedRequest", application_id, locale, _timestamp(timestamp))
    envelope["request"]["reason"] = "USER_INITIATED"
    return envelope


def build_can_fulfill_request(
    intent_name: str,
    slots: dict[str, str] | None = None,
    *,
    application_id: str = LOCAL_APP_ID,
    locale: str = "en-US",
    timestamp: datetime | None = None,
) -> dict[str, Any]:
    """A ``CanFulfillIntentRequest`` (skill name-free utterance routing)."""
    envelope = _envelope("CanFulfillIntentRequest", application_id, locale, _timestamp(timestamp))
    envelope["request"]["intent"] = {
        "name": intent_name,
        "slots": {
            name: {"name": name, "value": value} for name, value in (slots or {}).items()
        },
    }
    return envelope
