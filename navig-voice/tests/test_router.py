"""The NAVIG Reflex seam: fixed argv, JSON contract, delegation and fallbacks.

Every test injects a runner — nothing here spawns ``navig``, opens a socket or calls
a model. The contract under test is the core CLI's Answer envelope; when the router
is absent/declines, the local NLU/skills path must run exactly as before.
"""

from __future__ import annotations

import json

from navig_voice.router import (
    CommandResult,
    RouterClient,
    answer_from_payload,
    plan_from_answer,
)

HELP = "--plan --execute --commit --json --profile"


# ── scripted CLI ────────────────────────────────────────────────────────────


def _ok(payload: object) -> CommandResult:
    return CommandResult(ok=True, stdout=json.dumps(payload))


def _fail(message: str) -> CommandResult:
    return CommandResult(ok=False, returncode=2, stdout=json.dumps({"ok": False, "error": message}))


def _answer(**values: object) -> dict:
    base: dict = {
        "ok": True,
        "speech": "",
        "display_text": "",
        "data": {},
        "directives": [],
        "suggestions": [],
        "table": None,
        "json": None,
    }
    base.update(values)
    return base


def _plan_answer(
    tool: str = "home.on",
    token: str = "plan-r1",
    destructive: bool = False,
    **values: object,
) -> dict:
    return _answer(
        speech="I would turn on the desk lamp.",
        display_text="home.on → desk-lamp",
        plan={
            "tool": tool,
            "token": token,
            "destructive": destructive,
            "target": "desk-lamp",
            "profile": "fast",
        },
        **values,
    )


class FakeCli:
    """A scripted ``navig ask``: records argv and returns per-call-kind payloads."""

    def __init__(
        self,
        *,
        help_text: str | None = HELP,
        plan: object = None,
        commit: object = None,
        execute: object = None,
        ask: object = None,
    ) -> None:
        self.help_text = help_text
        self.plan_response = plan
        self.commit_response = commit
        self.execute_response = execute
        self.ask_response = ask
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout: float) -> CommandResult:
        self.calls.append(list(argv))
        args = list(argv[2:])
        if args[:1] == ["--help"]:
            if self.help_text is None:
                return CommandResult(ok=False, returncode=127, missing=True)
            return CommandResult(ok=True, stdout=self.help_text)
        if "--commit" in args:
            return self._resolve(self.commit_response)
        if "--plan" in args and "--execute" in args:
            return self._resolve(self.execute_response)
        if "--plan" in args:
            return self._resolve(self.plan_response)
        return self._resolve(self.ask_response)

    @staticmethod
    def _resolve(scripted: object) -> CommandResult:
        if scripted is None:
            return CommandResult(ok=False, returncode=1, stderr="no scripted response")
        if isinstance(scripted, CommandResult):
            return scripted
        return _ok(scripted)

    def kinds(self) -> list[str]:
        found: list[str] = []
        for call in self.calls:
            if "--help" in call:
                found.append("help")
            elif "--commit" in call:
                found.append("commit")
            elif "--execute" in call:
                found.append("execute")
            elif "--plan" in call:
                found.append("plan")
            else:
                found.append("ask")
        return found


# ── RouterClient ────────────────────────────────────────────────────────────


def test_the_router_is_asked_with_a_fixed_argv_list():
    cli = FakeCli(plan=_plan_answer(), commit=_answer(speech="done"))
    client = RouterClient(runner=cli, profile="safe")

    assert client.available() is True
    client.plan("turn on the desk lamp")
    client.execute("turn on the desk lamp")
    client.commit("plan-r1", text="turn on the desk lamp")

    assert cli.calls[0][1:] == ["ask", "--help"]
    assert cli.calls[1][1:] == [
        "ask", "turn on the desk lamp", "--plan", "--profile", "safe", "--json",
    ]
    assert cli.calls[2][1:] == [
        "ask", "turn on the desk lamp", "--plan", "--execute", "--profile", "safe", "--json",
    ]
    # QUESTION stays a required positional on `navig ask`: the commit carries it.
    assert cli.calls[3][1:] == [
        "ask", "turn on the desk lamp", "--commit", "plan-r1", "--json",
    ]
    assert client.last_error == ""


def test_a_second_process_commit_sends_a_placeholder_question():
    """`--confirm <token>` has no original utterance; the positional is still filled."""
    cli = FakeCli(commit=_answer(speech="done"))
    client = RouterClient(runner=cli)

    assert client.commit("plan-r1") is not None
    assert cli.calls[1][1:] == ["ask", "confirm", "--commit", "plan-r1", "--json"]


def test_an_absent_cli_is_unavailable_and_actionable():
    cli = FakeCli(help_text=None)
    client = RouterClient(runner=cli)

    assert client.available() is False
    assert client.plan("anything") is None
    assert "unavailable" in client.unavailable().lower()
    # The probe is cached: the second call does not run the CLI again.
    assert client.available() is False
    assert [call[1:] for call in cli.calls] == [["ask", "--help"]]


def test_a_pre_reflex_cli_is_refused():
    """An older `navig ask` has --plan but neither --commit nor --json: refuse it."""
    cli = FakeCli(help_text="Usage: navig ask QUESTION [--plan] [--execute]")
    client = RouterClient(runner=cli)

    assert client.available() is False
    assert client.commit("plan-r1") is None
    assert cli.kinds() == ["help"]  # the refusal never runs a real call


def test_a_failure_carries_an_actionable_reason():
    cli = FakeCli(plan=_fail("no registered action matched — asking the assistant"))
    client = RouterClient(runner=cli)

    assert client.plan("what is the meaning of life") is None
    assert "no registered action matched" in client.last_error


def test_the_answer_payload_shapes_are_accepted():
    flat = _answer(speech="hi")
    nested = {"answer": _answer(speech="hi")}
    in_data = {"data": {"answer": _answer(speech="hi")}}
    for payload in (flat, nested, in_data):
        assert answer_from_payload(payload)["speech"] == "hi"
    # Prose from a pre-Reflex --plan is not an Answer.
    assert answer_from_payload({"intent": "coding"}) is None
    assert answer_from_payload(None) is None


def test_plan_metadata_is_read_from_either_position():
    direct = _answer(plan={"tool": "home.on", "token": "t1"})
    nested = _answer(data={"plan": {"tool": "home.on", "token": "t2"}})
    assert plan_from_answer(direct)["token"] == "t1"
    assert plan_from_answer(nested)["token"] == "t2"
    assert plan_from_answer(_answer()) is None


def test_an_unknown_profile_falls_back_to_fast():
    assert RouterClient(runner=FakeCli()).profile == "fast"
    assert RouterClient(runner=FakeCli(), profile="turbo").profile == "fast"


# ── engine delegation ───────────────────────────────────────────────────────

COMMITTED = _answer(
    speech="Turned on the desk lamp.",
    display_text="desk-lamp: on",
    table={"columns": ["device", "state"], "rows": [["desk-lamp", "on"]]},
)


def _engine(make_engine, cli: FakeCli, profile: str = "fast"):
    return make_engine(router=RouterClient(runner=cli, profile=profile))


def test_the_router_commits_a_plan_in_the_fast_profile(make_engine):
    cli = FakeCli(plan=_plan_answer(), commit=COMMITTED)
    engine = _engine(make_engine, cli)

    reply = engine.ask("turn on the desk lamp")

    assert reply.ok is True
    assert reply.speech == "Turned on the desk lamp."
    assert reply.skill == "router"
    assert cli.kinds() == ["help", "plan", "commit"]
    commit_call = cli.calls[2]
    # QUESTION stays a required positional: the original utterance rides with the token.
    assert commit_call[2] == "turn on the desk lamp"
    assert commit_call[commit_call.index("--commit") + 1] == "plan-r1"
    assert reply.table == COMMITTED["table"]
    # The local skills were never touched: the router answered the turn.
    assert engine.home.calls == []


class StrictCli(FakeCli):
    """A CLI that keeps QUESTION required: a token-only commit is an error."""

    def __call__(self, argv: list[str], timeout: float) -> CommandResult:
        args = list(argv[2:])
        if "--commit" in args and args.index("--commit") == 0:
            self.calls.append(list(argv))
            return CommandResult(
                ok=False, returncode=2, stderr="Missing argument 'QUESTION'"
            )
        return super().__call__(argv, timeout)


def test_a_token_only_commit_is_never_sent(make_engine):
    """Regression: the live failure was a question-less `ask --commit` argv."""
    cli = StrictCli(plan=_plan_answer(), commit=COMMITTED)
    engine = _engine(make_engine, cli)

    reply = engine.ask("turn on the desk lamp")

    assert reply.speech == "Turned on the desk lamp."  # the committed answer, not the plan
    assert "--commit" not in reply.speech
    commit_calls = [call for call in cli.calls if "--commit" in call]
    assert commit_calls and commit_calls[0][2] == "turn on the desk lamp"


def test_force_plan_returns_the_token_without_committing(make_engine):
    cli = FakeCli(plan=_plan_answer(), commit=COMMITTED)
    engine = _engine(make_engine, cli)

    reply = engine.plan("turn on the desk lamp")

    assert reply.plan is not None
    assert reply.plan["token"] == "plan-r1"
    assert reply.data["requires_confirmation"] is True
    assert "commit" not in cli.kinds()


def test_a_destructive_plan_is_never_committed(make_engine):
    cli = FakeCli(plan=_plan_answer(destructive=True), commit=COMMITTED)
    engine = _engine(make_engine, cli)

    reply = engine.ask("turn off everything")

    assert reply.data["requires_confirmation"] is True
    assert "commit" not in cli.kinds()


def test_the_safe_profile_never_auto_commits(make_engine):
    cli = FakeCli(plan=_plan_answer(), commit=COMMITTED)
    engine = _engine(make_engine, cli, profile="safe")

    reply = engine.ask("turn on the desk lamp")

    assert reply.plan["token"] == "plan-r1"
    assert "commit" not in cli.kinds()


def test_a_read_only_tool_executes_deterministically(make_engine):
    cli = FakeCli(
        plan=_plan_answer(tool="home.status", token=""),
        execute=_answer(speech="The house is fine.", display_text="3 devices reachable"),
    )
    engine = _engine(make_engine, cli)

    reply = engine.ask("home status")

    assert reply.speech == "The house is fine."
    assert "execute" in cli.kinds()
    assert "commit" not in cli.kinds()


def test_an_unmatched_utterance_falls_back_to_the_local_nlu(make_engine):
    cli = FakeCli(plan=CommandResult(ok=True, stdout="Intent route: coding (confidence=0.50)"))
    engine = _engine(make_engine, cli)

    reply = engine.ask("turn on the desk lamp")

    assert reply.skill == "home"
    assert engine.home.calls  # the local home skill ran exactly as before
    assert "commit" not in cli.kinds()


def test_an_unavailable_cli_falls_back_to_the_local_nlu(make_engine):
    cli = FakeCli(help_text=None)
    engine = _engine(make_engine, cli)

    reply = engine.ask("turn on the desk lamp")

    assert reply.ok is True
    assert reply.skill == "home"
    assert cli.kinds() == ["help"]
    assert engine.home.calls


def test_confirm_commits_a_router_token_and_a_replay_returns_the_same_answer(make_engine):
    cli = FakeCli(plan=_plan_answer(), commit=COMMITTED)
    engine = _engine(make_engine, cli)

    first = engine.ask("", confirm_token="plan-r1")
    replay = engine.ask("", confirm_token="plan-r1")

    assert first.ok and replay.ok
    assert first.speech == replay.speech == "Turned on the desk lamp."
    assert cli.kinds().count("commit") == 2
    confirm_call = cli.calls[1]
    # No original utterance on `--confirm`: the positional is the documented placeholder.
    assert confirm_call[2] == "confirm"
    assert confirm_call[confirm_call.index("--commit") + 1] == "plan-r1"


def test_an_unknown_router_token_reports_the_core_hint(make_engine):
    cli = FakeCli(commit=_fail("unknown commit token — run --plan again"))
    engine = _engine(make_engine, cli)

    reply = engine.ask("", confirm_token="plan-gone")

    assert reply.ok is False
    assert "run --plan again" in reply.speech
    assert reply.data["token"] == "plan-gone"


def test_a_failed_commit_keeps_the_plan_and_the_token(make_engine):
    cli = FakeCli(plan=_plan_answer(), commit=_fail("the provider timed out"))
    engine = _engine(make_engine, cli)

    reply = engine.ask("turn on the desk lamp")

    assert reply.data["requires_confirmation"] is True
    assert reply.plan["token"] == "plan-r1"
