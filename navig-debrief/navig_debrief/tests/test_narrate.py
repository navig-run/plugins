"""Plan authoring: cache first, one model call, plan enforced over the model."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig_debrief.facts import DebriefError
from navig_debrief.narrate import _cache_key, _instruction, author_plan
from navig_debrief.presentation import plan_skeleton, presentation_to_raw


@pytest.fixture()
def isolated_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path / "cache"
    monkeypatch.setenv("NAVIG_CACHE_DIR", str(cache))
    return cache


def test_empty_prompt_is_a_clear_error() -> None:
    with pytest.raises(DebriefError, match="empty proposal"):
        author_plan("   \n  ")


def test_instruction_has_no_frontmatter_and_carries_the_prompt() -> None:
    text = _instruction()
    assert not text.startswith("---")
    assert "{{prompt}}" in text
    assert "Hard rules" in text
    assert "proposed" in text


def test_model_result_is_forced_into_plan_mode(
    isolated_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from navig.llm import generate as llm_generate_mod

    def fake_generate(messages, **kwargs):
        prompt = messages[0]["content"]
        assert "greets visitors" in prompt
        # The model claims mode=completed; authoring must force it back to plan.
        return (
            "```json\n"
            + json.dumps(
                {
                    "mode": "completed",
                    "title": "Widget",
                    "slides": [
                        {"id": "hero", "kind": "hero", "headline": "A widget", "pill": "proposed"},
                    ],
                }
            )
            + "\n```"
        )

    monkeypatch.setattr(llm_generate_mod, "llm_generate", fake_generate)
    deck = author_plan("A widget that greets visitors")
    assert deck.mode == "plan"
    assert deck.slides[0].get("pill") == "proposed"


def test_model_completed_pill_on_plan_is_rejected(
    isolated_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from navig.llm import generate as llm_generate_mod

    def fake_generate(messages, **kwargs):
        return json.dumps(
            {
                "title": "Widget",
                "slides": [
                    {"id": "hero", "kind": "hero", "headline": "x", "pill": "shipped"}
                ],
            }
        )

    monkeypatch.setattr(llm_generate_mod, "llm_generate", fake_generate)
    with pytest.raises(DebriefError, match="proposed"):
        author_plan("greets")


def test_garbage_model_output_is_a_clear_error(
    isolated_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from navig.llm import generate as llm_generate_mod

    monkeypatch.setattr(
        llm_generate_mod, "llm_generate", lambda *a, **k: "I could not do that."
    )
    with pytest.raises(DebriefError, match="did not return a presentation"):
        author_plan("anything at all")


def test_provider_failure_is_a_clear_error(
    isolated_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from navig.llm import generate as llm_generate_mod

    def boom(*args, **kwargs):
        raise RuntimeError("no provider configured")

    monkeypatch.setattr(llm_generate_mod, "llm_generate", boom)
    with pytest.raises(DebriefError, match="authoring failed"):
        author_plan("anything at all")


def test_cache_hit_skips_the_model(
    isolated_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from navig.cache_store import write_json_cache

    ask = "A cached widget proposal"
    cached = presentation_to_raw(plan_skeleton(ask))
    write_json_cache(_cache_key(" ".join(ask.split())), cached)

    from navig.llm import generate as llm_generate_mod

    def must_not_run(*args, **kwargs):
        raise AssertionError("model called despite a cache hit")

    monkeypatch.setattr(llm_generate_mod, "llm_generate", must_not_run)
    deck = author_plan(ask)
    assert deck.mode == "plan"
    assert deck.slides[0]["kind"] == "hero"
