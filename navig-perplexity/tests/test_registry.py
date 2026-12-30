"""Model capability inference — from the live labels, never a hardcoded list."""

from __future__ import annotations

from navig_perplexity import registry

LIVE = [
    {"label": "Best"},
    {"label": "GPT-6.1 Sol"},
    {"label": "Gemini 3.8 Flash"},
    {"label": "Claude Sonnet 5.5"},
    {"label": "Kimi K3 Thinking"},
    {"label": "GLM 5.3 Thinking"},
    {"label": "Grok 4.7"},
    {"label": "GPT-6 Astra Max", "gated": True},
]


def caps() -> list[registry.ModelCap]:
    return registry.build(LIVE)


def test_a_thinking_model_is_recognised_by_its_label():
    by_label = {c.label: c for c in caps()}
    assert by_label["Kimi K3 Thinking"].thinking is True
    assert by_label["GLM 5.3 Thinking"].thinking is True
    assert by_label["Claude Sonnet 5.5"].thinking is False
    assert by_label["Gemini 3.8 Flash"].thinking is False


def test_a_flash_model_is_fast_and_a_thinking_model_reasons():
    by_label = {c.label: c for c in caps()}
    assert by_label["Gemini 3.8 Flash"].trait("speed") == 3
    assert by_label["Gemini 3.8 Flash"].trait("reasoning") == 0
    assert by_label["Kimi K3 Thinking"].trait("reasoning") == 3
    assert by_label["Kimi K3 Thinking"].trait("speed") == 1


def test_a_writer_family_scores_for_writing():
    by_label = {c.label: c for c in caps()}
    assert by_label["Claude Sonnet 5.5"].trait("writing") == 3
    assert by_label["Grok 4.7"].trait("writing") == 3
    # A model with no writer signal in its name keeps the neutral score, not a writer's.
    plain = registry.describe("Nemotron 3.5 Super VL Thinking")
    assert plain.trait("writing") < 3


def test_best_is_deliberately_average():
    best = next(c for c in caps() if c.label == "Best")
    assert set(best.traits.values()) == {2}


def test_gated_tiers_are_flagged_and_never_selected():
    gated = [c for c in caps() if c.gated]
    assert [c.label for c in gated] == ["GPT-6 Astra Max"]
    assert registry.best(caps(), "reasoning") is not None
    assert registry.best(caps(), "reasoning").gated is False


def test_find_is_exact_first_then_prefix_then_substring():
    all_caps = caps()
    assert registry.find(all_caps, "Kimi K3 Thinking").label == "Kimi K3 Thinking"
    assert registry.find(all_caps, "kimi k3").label == "Kimi K3 Thinking"
    assert registry.find(all_caps, "sonnet").label == "Claude Sonnet 5.5"
    assert registry.find(all_caps, "does-not-exist") is None


def test_best_can_be_restricted_to_thinking_models():
    thinking = registry.best(caps(), "writing", require_thinking=True)
    assert thinking is not None and thinking.thinking is True
    plain = registry.best(caps(), "writing", require_thinking=False)
    assert plain is not None and plain.thinking is False


def test_thinking_models_excludes_gated_and_plain():
    labels = [c.label for c in registry.thinking_models(caps())]
    assert labels == ["Kimi K3 Thinking", "GLM 5.3 Thinking"]


def test_capability_payload_is_json_ready():
    payload = caps()[0].as_dict()
    assert set(payload) == {"label", "family", "gated", "thinking", "auto_router", "traits", "notes"}
    assert payload["traits"].keys() == {"speed", "writing", "reasoning", "research"}

