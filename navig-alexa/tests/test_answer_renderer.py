"""One Answer, rendered for Alexa — and the router seam that produces it.

``answer_to_response`` maps the shared Answer wire shape onto the response envelope;
``Backend.route`` fetches that Answer through the fixed ``navig ask`` argv contract.
Everything is injected: no network, no subprocess, no LLM.
"""

from __future__ import annotations

import json

from navig_alexa.answer import (
    answer_from_payload,
    answer_to_response,
    plan_from_answer,
)
from navig_alexa.backend import Backend, CommandResult, Outcome
from navig_alexa.config import Settings
from navig_alexa.handler import SkillHandler


# ── answer_to_response ─────────────────────────────────────────────────────


def test_speech_becomes_escaped_ssml_and_display_text_becomes_a_card():
    answer = {
        "speech": "<b>Turned</b> on the & lamp.",
        "display_text": "desk-lamp: on",
        "data": {"title": "NAVIG home"},
    }

    envelope = answer_to_response(answer)

    ssml = envelope["response"]["outputSpeech"]["ssml"]
    assert ssml.startswith("<speak>") and ssml.endswith("</speak>")
    assert "<b>" not in ssml and "&lt;b&gt;" in ssml
    assert "&amp;" in ssml
    card = envelope["response"]["card"]
    assert card["type"] == "Simple"
    assert card["title"] == "NAVIG home"
    assert card["content"] == "desk-lamp: on"
    assert envelope["response"]["shouldEndSession"] is True


def test_speech_is_trimmed_to_alexas_cap():
    envelope = answer_to_response({"speech": "a " * 6000, "display_text": "long"})
    ssml = envelope["response"]["outputSpeech"]["ssml"]
    assert len(ssml) <= len("<speak></speak>") + 5600 + 1


def test_the_first_suggestion_is_the_reprompt_and_keeps_the_session_open():
    envelope = answer_to_response(
        {
            "speech": "Which room?",
            "display_text": "Which room?",
            "suggestions": ["Office", "Bedroom"],
        }
    )

    reprompt = envelope["response"]["reprompt"]["outputSpeech"]["ssml"]
    assert "Office" in reprompt
    assert envelope["response"]["shouldEndSession"] is False


def test_a_plan_keeps_the_session_open_for_the_confirmation():
    envelope = answer_to_response(
        {
            "speech": "I can turn on the desk lamp. Confirm?",
            "plan": {"tool": "home.on", "token": "plan-r1"},
        }
    )

    assert envelope["response"]["shouldEndSession"] is False


def test_directives_pass_through_unchanged():
    directives = [{"type": "AudioPlayer.Play", "playBehavior": "REPLACE_ALL", "audioItem": {}}]
    envelope = answer_to_response({"speech": "Playing.", "directives": directives})
    assert envelope["response"]["directives"] == directives


def test_legacy_kind_directives_are_not_dropped():
    """Core tolerates legacy `kind` while producers migrate; rendering must not drop it."""
    legacy = [{"kind": "highlight", "params": {"target": "desk-lamp"}}]
    envelope = answer_to_response({"speech": "hi", "directives": legacy})
    assert envelope["response"]["directives"] == legacy


def test_display_text_is_the_spoken_line_when_speech_is_empty():
    envelope = answer_to_response({"ok": False, "display_text": "The lamp is unreachable."})
    assert "unreachable" in envelope["response"]["outputSpeech"]["ssml"]
    assert envelope["response"]["card"]["content"] == "The lamp is unreachable."


def test_an_empty_answer_still_produces_a_valid_response():
    envelope = answer_to_response({})
    assert envelope["version"] == "1.0"
    assert envelope["response"]["outputSpeech"]["type"] == "SSML"


# ── payload shapes ─────────────────────────────────────────────────────────


def test_the_answer_envelope_shapes_are_accepted():
    flat = {"speech": "hi"}
    nested = {"answer": {"speech": "hi"}}
    in_data = {"data": {"answer": {"speech": "hi"}}}
    for payload in (flat, nested, in_data):
        assert answer_from_payload(payload) == {"speech": "hi"}


def test_prose_and_error_envelopes_are_not_answers():
    assert answer_from_payload(None) is None
    assert answer_from_payload("Intent route: coding") is None
    assert answer_from_payload({"ok": False, "error": "unknown token"}) is None
    assert answer_from_payload({"intent": "coding"}) is None


def test_plan_metadata_is_read_from_either_position():
    assert plan_from_answer({"plan": {"token": "t1"}})["token"] == "t1"
    assert plan_from_answer({"data": {"plan": {"token": "t2"}}})["token"] == "t2"
    assert plan_from_answer({"speech": "hi"}) is None


# ── Backend.route ──────────────────────────────────────────────────────────


class FakeRunner:
    """A scripted ``navig``: records argv, answers by call shape."""

    def __init__(self, *, plan=None, commit=None) -> None:
        self.plan = plan
        self.commit = commit
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout=8.0):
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
            return CommandResult(ok=False, returncode=2, stderr="unexpected")
        return CommandResult(ok=True, stdout=json.dumps(scripted))


def _backend(runner, *, ask_available=True):
    return Backend(
        settings=Settings(),
        runner=runner,
        availability=lambda verb: ask_available and verb == "ask",
    )


PLAN = {
    "ok": True,
    "speech": "I would turn on the desk lamp.",
    "plan": {"tool": "home.on", "token": "plan-r1", "destructive": False},
}
COMMITTED = {
    "ok": True,
    "speech": "Turned on the desk lamp.",
    "display_text": "desk-lamp: on",
}


def test_route_plans_then_commits_with_the_fixed_argv():
    runner = FakeRunner(plan=PLAN, commit=COMMITTED)
    backend = _backend(runner)

    answer = backend.route("turn on the desk lamp")

    assert answer == COMMITTED
    assert runner.calls[0][1:] == [
        "ask", "turn on the desk lamp", "--plan", "--profile", "fast", "--json",
    ]
    # QUESTION stays a required positional on `navig ask`: the commit carries it.
    assert runner.calls[1][1:] == [
        "ask", "turn on the desk lamp", "--commit", "plan-r1", "--json",
    ]


class StrictRunner(FakeRunner):
    """A CLI that keeps QUESTION required: a token-only commit is an error."""

    def __call__(self, argv, timeout=8.0):
        args = list(argv[1:])
        if "--commit" in args and args.index("--commit") == 1:
            self.calls.append(list(argv))
            return CommandResult(ok=False, returncode=2, stderr="Missing argument 'QUESTION'")
        return super().__call__(argv, timeout)


def test_a_token_only_commit_never_replaces_the_committed_answer():
    """Regression: live Alexa spoke the plan token because the commit argv was rejected."""
    runner = StrictRunner(plan={**PLAN, "speech": "Say commit plan-r1 to run it."}, commit=COMMITTED)
    backend = _backend(runner)

    answer = backend.route("turn on the desk lamp")

    assert answer == COMMITTED
    assert "commit plan-r1" not in (answer or {}).get("speech", "")
    commit_calls = [call for call in runner.calls if "--commit" in call]
    assert commit_calls and commit_calls[0][2] == "turn on the desk lamp"


def test_route_never_commits_a_destructive_plan():
    runner = FakeRunner(
        plan={**PLAN, "plan": {"tool": "home.off", "token": "plan-r2", "destructive": True}},
        commit=COMMITTED,
    )
    backend = _backend(runner)

    answer = backend.route("turn off everything")

    assert answer is not None
    assert "--commit" not in " ".join(runner.calls[-1])


def test_route_returns_none_when_the_router_is_absent():
    backend = _backend(FakeRunner(plan=PLAN, commit=COMMITTED), ask_available=False)
    assert backend.route("turn on the desk lamp") is None


def test_route_returns_none_when_the_router_declines():
    runner = FakeRunner(plan=CommandResult(ok=True, stdout="Intent route: coding"))
    assert _backend(runner).route("what is the meaning of life") is None


def test_route_returns_none_for_an_error_envelope():
    runner = FakeRunner(plan={"ok": False, "error": "no registered action matched"})
    assert _backend(runner).route("hello") is None


def test_device_prefers_a_routed_answer_and_skips_the_old_chain():
    runner = FakeRunner(plan=PLAN, commit=COMMITTED)
    backend = _backend(runner)

    outcome = backend.device("on", "desk lamp")

    assert outcome.ok is True
    assert outcome.answer == COMMITTED
    assert all("home" not in call for call in runner.calls)


def test_a_destructive_device_plan_is_reported_not_executed():
    runner = FakeRunner(
        plan={**PLAN, "plan": {"tool": "home.off", "token": "plan-r3", "destructive": True}},
        commit=COMMITTED,
    )

    outcome = _backend(runner).device("off", "desk lamp")

    assert outcome.answer is not None
    assert outcome.answer["plan"]["destructive"] is True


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


def _device_request(device: str = "desk lamp") -> dict:
    return {
        "version": "1.0",
        "request": {
            "type": "IntentRequest",
            "intent": {
                "name": "DeviceOnIntent",
                "slots": {"device": {"name": "device", "value": device}},
            },
        },
    }


def test_the_handler_renders_a_routed_answer_instead_of_the_legacy_outcome():
    answer = {
        "ok": True,
        "speech": "Turned on the desk lamp.",
        "display_text": "desk-lamp: on",
        "suggestions": ["turn it off"],
        "directives": [{"type": "Dialog.UpdateDynamicEntities"}],
    }
    handler = SkillHandler(
        backend=_StubBackend(Outcome(True, "legacy speech", answer=answer))
    )

    response = handler.handle(_device_request())

    assert "Turned on the desk lamp." in response["response"]["outputSpeech"]["ssml"]
    assert response["response"]["card"]["content"] == "desk-lamp: on"
    assert "turn it off" in response["response"]["reprompt"]["outputSpeech"]["ssml"]
    assert response["response"]["directives"] == answer["directives"]
    assert response["response"]["shouldEndSession"] is False


def test_the_handler_keeps_the_legacy_outcome_when_no_answer_is_present():
    handler = SkillHandler(backend=_StubBackend(Outcome(True, "Okay, turned on the lamp.")))

    response = handler.handle(_device_request())

    assert "turned on the lamp" in response["response"]["outputSpeech"]["ssml"]
    assert response["response"].get("reprompt") is None
    assert response["response"]["shouldEndSession"] is True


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

    answer = _backend(runner).route("turn on the lamp")

    assert answer == CLARIFY
    assert all("lights" not in call and "home" not in call for call in runner.calls)
    assert len(runner.calls) == 1  # only the plan call — no legacy provider chain


def test_route_returns_none_for_an_answer_without_a_tool_or_slot():
    """A genuine non-match still declines to the legacy chain."""
    runner = FakeRunner(plan={"ok": True, "speech": "I can't do that."})
    assert _backend(runner).route("hello there") is None


def test_the_handler_speaks_the_clarifying_question_and_re_asks_it():
    handler = SkillHandler(
        backend=_StubBackend(Outcome(True, "legacy speech", answer=CLARIFY))
    )

    response = handler.handle(_device_request())

    ssml = response["response"]["outputSpeech"]["ssml"]
    assert "Which one do you mean for home.on?" in ssml
    assert "desk-lamp" in ssml and "govee-lamp" in ssml
    # The reprompt is the question itself, not a bare candidate label.
    assert "Which one" in response["response"]["reprompt"]["outputSpeech"]["ssml"]
    assert response["response"]["shouldEndSession"] is False
