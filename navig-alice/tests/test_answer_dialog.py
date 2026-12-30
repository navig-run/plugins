"""One Answer, rendered for Alice (Yandex Dialogs) — plus the router seam.

``answer_to_dialog`` maps the shared Answer wire shape onto the Dialogs envelope and
always passes ``protocol.validate_response``; ``Backend.route`` fetches that Answer
through the fixed ``navig ask`` argv contract. No network, no subprocess, no LLM.
"""

from __future__ import annotations

import json

from navig_alice import protocol
from navig_alice.answer import (
    answer_from_payload,
    answer_to_dialog,
    directives_object,
    plan_from_answer,
)
from navig_alice.backend import Backend, CommandResult, Outcome
from navig_alice.config import Settings
from navig_alice.handler import AliceHandler


# ── answer_to_dialog ───────────────────────────────────────────────────────


def test_display_text_is_the_message_and_speech_is_the_tts():
    answer = {
        "speech": "Включил лампу.",
        "display_text": "Лампа: включена",
        "suggestions": ["Выключи лампу"],
        "directives": [{"type": "highlight", "target": "lamp"}],
    }

    envelope = answer_to_dialog(answer)

    body = envelope["response"]
    assert body["text"] == "Лампа: включена"
    assert body["tts"] == "Включил лампу."
    assert body["buttons"][0]["title"] == "Выключи лампу"
    assert body["directives"] == {"items": [{"type": "highlight", "target": "lamp"}]}
    assert body["end_session"] is True
    assert envelope["session_state"]["ok"] is True
    assert protocol.validate_response(envelope) == []


def test_the_protocol_caps_are_respected():
    answer = {
        "speech": "<b>" + "я" * 3000 + "</b>",
        "display_text": "т" * 3000,
        "suggestions": [f"вариант {index}" for index in range(9)],
    }

    envelope = answer_to_dialog(answer)
    body = envelope["response"]

    assert len(body["text"]) <= protocol.MAX_TEXT_CHARS
    assert len(body["tts"]) <= protocol.MAX_TTS_CHARS
    assert "<" not in body["tts"] and ">" not in body["tts"]
    assert len(body["buttons"]) <= protocol.MAX_BUTTONS
    assert all(len(button["title"]) <= protocol.MAX_BUTTON_TITLE for button in body["buttons"])
    assert protocol.validate_response(envelope) == []


def test_a_plan_keeps_the_session_open_and_carries_the_token():
    answer = {
        "speech": "Подтверди включение лампы.",
        "plan": {"tool": "home.on", "token": "plan-r1", "destructive": False},
    }

    envelope = answer_to_dialog(answer)

    assert envelope["response"]["end_session"] is False
    state = envelope["session_state"]
    assert state["plan"] == {"token": "plan-r1", "tool": "home.on", "destructive": False}
    assert state["commit_token"] == "plan-r1"
    assert protocol.validate_response(envelope) == []


def test_directives_may_already_be_an_object():
    assert directives_object({"audio_player": {"action": "Stop"}}) == {
        "audio_player": {"action": "Stop"}
    }
    assert directives_object([{"type": "open"}]) == {"items": [{"type": "open"}]}
    assert directives_object([]) is None
    assert directives_object(None) is None


def test_legacy_kind_directives_are_not_dropped():
    """Core tolerates legacy `kind` while producers migrate; rendering must not drop it."""
    legacy = [{"kind": "highlight", "params": {"target": "lamp"}}]
    envelope = answer_to_dialog({"speech": "Готово.", "directives": legacy})
    assert envelope["response"]["directives"] == {"items": legacy}


def test_handler_policy_is_preserved_in_the_answer_envelope():
    session_state = {"v": 1, "intent": "device_on", "ok": True}
    analytics = protocol.analytics(
        protocol.analytics_event("alice_intent", {"intent": "device_on", "ok": True})
    )
    user_state = {"v": 1, "last_intent": "device_on", "last_ok": True}

    envelope = answer_to_dialog(
        {"speech": "Включил.", "display_text": "Включил."},
        session_state=session_state,
        user_state_update=user_state,
        analytics_data=analytics,
    )

    assert envelope["session_state"] == session_state
    assert envelope["user_state_update"] == user_state
    assert envelope["analytics"]["events"][0]["name"] == "alice_intent"


# ── payload shapes ─────────────────────────────────────────────────────────


def test_the_answer_envelope_shapes_are_accepted():
    assert answer_from_payload({"speech": "hi"}) == {"speech": "hi"}
    assert answer_from_payload({"answer": {"speech": "hi"}}) == {"speech": "hi"}
    assert answer_from_payload({"data": {"answer": {"speech": "hi"}}}) == {"speech": "hi"}


def test_prose_and_error_envelopes_are_not_answers():
    assert answer_from_payload(None) is None
    assert answer_from_payload("Не понял") is None
    assert answer_from_payload({"ok": False, "error": "unknown token"}) is None


def test_plan_metadata_is_read_from_either_position():
    assert plan_from_answer({"plan": {"token": "t1"}})["token"] == "t1"
    assert plan_from_answer({"data": {"plan": {"token": "t2"}}})["token"] == "t2"
    assert plan_from_answer({"speech": "hi"}) is None


# ── Backend.route ──────────────────────────────────────────────────────────


class FakeRunner:
    """A scripted ``navig``: records argv, answers plan/commit by shape."""

    def __init__(self, *, plan=None, commit=None) -> None:
        self.plan = plan
        self.commit = commit
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        args = list(argv[1:])
        if "--commit" in args:
            return self._resolve(self.commit)
        return self._resolve(self.plan)

    @staticmethod
    def _resolve(scripted):
        if isinstance(scripted, CommandResult):
            return scripted
        if scripted is None:
            return CommandResult(ok=False, stderr="unexpected")
        return CommandResult(ok=True, stdout=json.dumps(scripted))


def _backend(runner, *, ask_available=True):
    backend = Backend(
        settings=Settings(),
        runner=runner,
        availability=lambda verb: ask_available and verb == "ask",
    )
    backend._navig_present = True
    return backend


PLAN = {
    "ok": True,
    "speech": "Включу лампу.",
    "plan": {"tool": "home.on", "token": "plan-r1", "destructive": False},
}
COMMITTED = {"ok": True, "speech": "Включил лампу.", "display_text": "Лампа: включена"}


def test_route_plans_then_commits_with_the_fixed_argv():
    runner = FakeRunner(plan=PLAN, commit=COMMITTED)
    answer = _backend(runner).route("включи лампу")

    assert answer == COMMITTED
    assert runner.calls[0][1:] == [
        "ask", "включи лампу", "--plan", "--profile", "fast", "--json",
    ]
    # QUESTION stays a required positional on `navig ask`: the commit carries it.
    assert runner.calls[1][1:] == [
        "ask", "включи лампу", "--commit", "plan-r1", "--json",
    ]


class StrictRunner(FakeRunner):
    """A CLI that keeps QUESTION required: a token-only commit is an error."""

    def __call__(self, argv, timeout):
        args = list(argv[1:])
        if "--commit" in args and args.index("--commit") == 1:
            self.calls.append(list(argv))
            return CommandResult(ok=False, returncode=2, stderr="Missing argument 'QUESTION'")
        return super().__call__(argv, timeout)


def test_a_token_only_commit_never_replaces_the_committed_answer():
    """Regression: live Alice spoke the plan token because the commit argv was rejected."""
    runner = StrictRunner(
        plan={**PLAN, "speech": "Скажи commit plan-r1, чтобы выполнить."}, commit=COMMITTED
    )
    answer = _backend(runner).route("включи лампу")

    assert answer == COMMITTED
    assert "commit plan-r1" not in (answer or {}).get("speech", "")
    commit_calls = [call for call in runner.calls if "--commit" in call]
    assert commit_calls and commit_calls[0][2] == "включи лампу"


def test_route_returns_none_when_the_router_is_absent():
    runner = FakeRunner(plan=PLAN, commit=COMMITTED)
    assert _backend(runner, ask_available=False).route("включи лампу") is None
    assert runner.calls == []


def test_route_returns_none_when_the_router_declines():
    runner = FakeRunner(plan=CommandResult(ok=True, stdout="Не понял"))
    assert _backend(runner).route("привет") is None


def test_device_carries_the_routed_answer_and_skips_the_old_chain():
    runner = FakeRunner(plan=PLAN, commit=COMMITTED)
    backend = _backend(runner)

    outcome = backend.device("on", "лампу")

    assert outcome.ok is True
    assert outcome.answer == COMMITTED
    assert outcome.code == "device_on"


def test_the_old_chain_still_runs_when_the_router_declines():
    calls: list[list[str]] = []

    def runner(argv, timeout):
        calls.append(list(argv))
        if "ask" in argv[:2]:
            return CommandResult(ok=True, stdout="Не понял")  # the plan declines
        return CommandResult(ok=True, stdout=json.dumps({"ok": True}))

    backend = Backend(
        settings=Settings(),
        runner=runner,
        availability=lambda verb: verb in {"ask", "home"},
    )
    backend._navig_present = True

    outcome = backend.device("on", "лампу")

    assert outcome.code == "device_on"
    assert ["home", "on", "ламп", "--json"] in [call[1:] for call in calls]


# ── the handler renders the routed Answer ─────────────────────────────────


class _StubBackend:
    """Only what the handler calls for a device intent."""

    settings = Settings()

    def __init__(self, outcome: Outcome) -> None:
        self._outcome = outcome

    def device(self, action: str, device: str) -> Outcome:
        return self._outcome

    def available(self, verb: str) -> bool:
        return False


def _request(command: str = "включи лампу") -> protocol.DialogsRequest:
    return protocol.parse_request(
        {
            "request": {
                "type": "SimpleUtterance",
                "command": command,
                "original_utterance": command,
            },
            "session": {"new": False},
            "meta": {"locale": "ru-RU"},
        }
    )


def test_the_handler_renders_a_routed_answer_and_keeps_its_sections():
    answer = {
        "ok": True,
        "speech": "Включил лампу.",
        "display_text": "Лампа: включена",
        "suggestions": ["Выключи лампу"],
    }
    handler = AliceHandler(backend=_StubBackend(Outcome(True, "device_on", answer=answer)))

    envelope = handler.handle(_request())
    body = envelope["response"]

    assert body["text"] == "Лампа: включена"
    assert body["tts"] == "Включил лампу."
    assert body["buttons"][0]["title"] == "Выключи лампу"
    assert envelope["session_state"]["intent"] == "device_on"
    assert envelope["session_state"]["ok"] is True
    assert envelope["analytics"]["events"][0]["name"] == "alice_intent"
    assert protocol.validate_response(envelope) == []


def test_the_handler_keeps_the_legacy_outcome_without_an_answer():
    handler = AliceHandler(backend=_StubBackend(Outcome(True, "device_on")))

    envelope = handler.handle(_request())

    body = envelope["response"]
    assert body["text"]  # rendered from the local speech catalogue
    assert body["end_session"] is True
    assert envelope["session_state"]["intent"] == "device_on"
    assert protocol.validate_response(envelope) == []


# ── a clarifying question is an answer, not a decline ─────────────────────

CLARIFY = {
    "ok": True,
    "speech": "Which one do you mean for home.on? desk-lamp; govee-lamp",
    "display_text": "Which one do you mean for home.on? desk-lamp; govee-lamp",
    "data": {
        "matched": True,
        "executed": False,
        "needs_slot": "device",
        "candidates": [
            {"id": "desk-lamp", "label": "desk-lamp"},
            {"id": "govee-lamp", "label": "govee-lamp"},
        ],
    },
    "suggestions": ["desk-lamp", "govee-lamp"],
}


def test_route_returns_the_router_clarifying_question():
    """Two power-capable lights: the router asks which one; the surface must say it."""
    runner = FakeRunner(plan=CLARIFY)

    answer = _backend(runner).route("включи лампу")

    assert answer == CLARIFY
    assert all("lights" not in call and "home" not in call for call in runner.calls)
    assert len(runner.calls) == 1  # only the plan call — no legacy provider chain


def test_route_returns_none_for_an_answer_without_a_tool_or_slot():
    runner = FakeRunner(plan={"ok": True, "speech": "Не понял."})
    assert _backend(runner).route("привет") is None


def test_a_clarifying_answer_offers_candidate_buttons_and_keeps_the_session():
    envelope = answer_to_dialog(CLARIFY)
    body = envelope["response"]

    assert "Which one do you mean" in body["text"]
    assert "Which one do you mean" in body["tts"]
    assert [button["title"] for button in body["buttons"]] == ["desk-lamp", "govee-lamp"]
    assert body["end_session"] is False
    assert envelope["session_state"]["needs_slot"] == "device"
    assert protocol.validate_response(envelope) == []


def test_the_handler_speaks_the_clarifying_question_with_buttons():
    handler = AliceHandler(
        backend=_StubBackend(Outcome(True, "device_on", answer=CLARIFY))
    )

    envelope = handler.handle(_request())
    body = envelope["response"]

    assert "Which one do you mean" in body["text"]
    assert [button["title"] for button in body["buttons"]] == ["desk-lamp", "govee-lamp"]
    assert body["end_session"] is False
    assert envelope["session_state"]["intent"] == "device_on"
    assert protocol.validate_response(envelope) == []
