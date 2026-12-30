"""Routing: task detection, model choice, reasoning policy, and the promises about failure."""

from __future__ import annotations

import pytest

from navig_perplexity import registry, tasks

LIVE = [
    {"label": "Best"},
    {"label": "GPT-6.1 Sol"},
    {"label": "Gemini 3.8 Flash"},
    {"label": "Claude Sonnet 5.5 Thinking"},
    {"label": "GLM 5.3 Thinking"},
    {"label": "Nemotron 3.5 Super VL Thinking"},
    {"label": "Kimi K3 Thinking"},
    {"label": "Grok 4.7"},
    {"label": "GPT-6 Astra Max", "gated": True},
]


def caps() -> list[registry.ModelCap]:
    return registry.build(LIVE)


# ── task selection ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "prompt,expected",
    [
        ("give me 20 names for a cozy screensaver", "naming"),
        ("write launch copy for NAVIG Anchor", "marketing"),
        ("write a tweet thread about the release", "social"),
        ("translate this page into French", "translate"),
        ("rewrite this paragraph more tightly", "rewrite"),
        ("review this design and tell me what is wrong with it", "critique"),
        ("compare Postgres and SQLite for this workload", "compare"),
        ("analyse the competitor landscape", "analysis"),
        ("why does the build fail on Windows?", "investigate"),
        ("write an article about spatial browsers", "article"),
        ("research the state of local-first sync", "research"),
    ],
)
def test_auto_detects_the_task_from_the_prompt(prompt, expected):
    assert tasks.resolve_task("auto", prompt).name == expected


def test_an_explicit_task_wins_over_detection():
    assert tasks.resolve_task("marketing", "compare Postgres and SQLite").name == "marketing"


def test_aliases_map_operator_words_to_tasks():
    assert tasks.resolve_task("copy", "").name == "marketing"
    assert tasks.resolve_task("blog", "").name == "article"
    assert tasks.resolve_task("slogan", "").name == "naming"
    assert tasks.resolve_task("strategy", "").name == "analysis"


def test_an_unknown_task_is_an_error_that_lists_the_known_ones():
    with pytest.raises(tasks.RoutingError) as excinfo:
        tasks.resolve_task("interpretive-dance", "")
    assert "known tasks" in excinfo.value.hint


# ── model routing ────────────────────────────────────────────────────────


def test_writing_tasks_go_to_a_writer():
    decision = tasks.route("write an article about spatial browsers", models=caps())
    assert decision.task.name == "article"
    assert decision.model.label.startswith("Claude")


def test_analysis_wants_a_reasoning_model():
    decision = tasks.route("compare three architectures for this service", models=caps(), task="compare")
    assert decision.reasoning == "on"
    assert decision.model.thinking is True


def test_a_quick_lookup_does_not_turn_reasoning_on():
    decision = tasks.route("what is the capital of France", models=caps(), task="research")
    assert decision.reasoning == "off"
    assert decision.model.thinking is False


def test_creative_work_prefers_a_fast_capable_model():
    decision = tasks.route("brainstorm ten angles for the launch", models=caps(), task="brainstorm")
    assert decision.model.label in ("Gemini 3.8 Flash", "Best")
    assert decision.reasoning == "off"


def test_an_explicit_model_is_honoured():
    decision = tasks.route("write an article", models=caps(), model="Grok 4.7")
    assert decision.model.label == "Grok 4.7"


def test_an_explicit_gated_model_is_refused_not_substituted():
    with pytest.raises(tasks.RoutingError) as excinfo:
        tasks.route("write an article", models=caps(), model="GPT-6 Astra Max")
    assert "gated" in str(excinfo.value)


def test_an_unknown_explicit_model_is_refused():
    with pytest.raises(tasks.RoutingError):
        tasks.route("write", models=caps(), model="DeepSeek R9")


def test_reasoning_on_with_an_explicit_non_thinking_model_is_an_error():
    with pytest.raises(tasks.RoutingError) as excinfo:
        tasks.route("write", models=caps(), model="Gemini 3.8 Flash", reasoning="on")
    assert "reasoning" in str(excinfo.value).lower()


def test_reasoning_on_auto_selects_a_thinking_model():
    decision = tasks.route("work out the root cause", models=caps(), task="investigate", reasoning="on")
    assert decision.model.thinking is True
    assert decision.reasoning_via == "model"


def test_reasoning_off_avoids_thinking_models():
    decision = tasks.route("tighten this sentence", models=caps(), task="rewrite", reasoning="off")
    assert decision.model.thinking is False


def test_invalid_reasoning_value_is_refused():
    with pytest.raises(tasks.RoutingError):
        tasks.route("write", models=caps(), reasoning="sometimes")


def test_mode_defaults_to_search_and_rejects_unknown_modes():
    decision = tasks.route("write", models=caps())
    assert decision.mode == "search"
    with pytest.raises(tasks.RoutingError) as excinfo:
        tasks.route("write", models=caps(), mode="telepathy")
    assert "search" in excinfo.value.hint


def test_a_second_opinion_avoids_the_same_family():
    decision = tasks.route(
        "give me an independent view of this design",
        models=caps(),
        task="second-opinion",
        previous_model=None,
    )
    assert decision.model.thinking is True


def test_an_empty_account_is_an_error():
    with pytest.raises(tasks.RoutingError):
        tasks.route("write", models=[])


def test_the_decision_serialises_with_its_reasoning():
    payload = tasks.route("write an article", models=caps()).as_dict()
    assert payload["task"] == "article"
    assert payload["reasoning"] in ("on", "off")
    assert payload["model"] in {m["label"] for m in LIVE}
