"""The pure rules: answer normalisation, model matching, and the payload contract."""

from __future__ import annotations

from navig_perplexity.extract import (
    answer_payload,
    clean_text,
    current_model,
    find_model,
    is_mojibake,
    model_rows,
    one_line,
)


# ── answer text ──────────────────────────────────────────────────────────


def test_clean_text_keeps_structure_and_kills_the_noise():
    raw = "Intro line\n\n\n\n- one  \n- two\t\n\n\nOutro"
    assert clean_text(raw) == "Intro line\n\n- one\n- two\n\nOutro"


def test_clean_text_normalises_crlf_and_trims_the_edges():
    assert clean_text("\r\n  hello\r\nworld  \r\n") == "hello\nworld"


def test_clean_text_of_nothing_is_empty():
    assert clean_text("") == ""
    assert clean_text("   \n\n \t ") == ""


def test_one_line_shortens_without_losing_the_head():
    flat = one_line("a" * 300, limit=40)
    assert len(flat) == 40
    assert flat.endswith("…")
    assert flat.startswith("a" * 39)


def test_one_line_collapses_newlines_and_double_spaces():
    assert one_line("first\nsecond   third") == "first second third"


def test_mojibake_is_detected():
    # The app draws some prompt text as replacement glyphs; an agent should be told.
    assert is_mojibake("привет \ufffd\ufffd мир")
    assert not is_mojibake("plain ascii")


# ── the model menu ───────────────────────────────────────────────────────


def _items():
    return [
        {"label": "Best", "detail": "Selects the best available model", "role": "menuitemradio"},
        {"label": "GPT-6.1 Sol", "detail": "", "role": "menuitemradio", "current": True},
        {"label": "GPT-6 Astra Max", "detail": "", "role": "menuitem"},
        {"label": "Kimi K3 Thinking", "detail": "", "role": "menuitemradio"},
        {"label": "Claude Sonnet 5.5", "detail": "", "role": "menuitemradio"},
    ]


def test_rows_mark_a_submenu_entry_as_gated():
    rows = model_rows(_items())
    assert [r["label"] for r in rows if r["gated"]] == ["GPT-6 Astra Max"]
    assert [r["label"] for r in rows if not r["gated"]] == [
        "Best",
        "GPT-6.1 Sol",
        "Kimi K3 Thinking",
        "Claude Sonnet 5.5",
    ]


def test_rows_drop_empty_labels_and_keep_the_subtitle():
    rows = model_rows([{"label": "  ", "role": "menuitemradio"}, _items()[0]])
    assert len(rows) == 1
    assert rows[0]["detail"] == "Selects the best available model"


def test_find_model_is_exact_first_then_prefix():
    rows = model_rows(_items())
    assert find_model(rows, "Kimi K3 Thinking")["label"] == "Kimi K3 Thinking"
    assert find_model(rows, "Claude Sonnet 5.5")["label"] == "Claude Sonnet 5.5"


def test_find_model_ignores_case_spacing_and_punctuation():
    rows = model_rows(_items())
    # "gpt 6.1 sol" is what a human types after reading the badge, not the exact label.
    assert find_model(rows, "gpt 6.1 sol")["label"] == "GPT-6.1 Sol"
    assert find_model(rows, "KIMI K3 THINKING")["label"] == "Kimi K3 Thinking"


def test_find_model_returns_none_for_an_unknown_name():
    assert find_model(model_rows(_items()), "DeepSeek R9") is None


def test_current_model_reads_the_checkmark():
    assert current_model(model_rows(_items())) == "GPT-6.1 Sol"
    assert current_model([]) == ""


# ── the payload an agent consumes ────────────────────────────────────────


def test_payload_carries_the_answer_sources_and_numbers():
    payload = answer_payload(
        question="what?",
        answer="  the answer  ",
        sources=["https://a", "https://a", "https://b"],
        model="Grok 4.7",
        thread="abc",
        elapsed=3.14159,
    )
    assert payload["ok"] is True
    assert payload["answer"] == "the answer"
    assert payload["sources"] == ["https://a", "https://b"]
    assert payload["elapsed_s"] == 3.1
    assert payload["chars"] == 10


def test_an_empty_answer_is_not_ok():
    payload = answer_payload(question="q", answer="   ", sources=[])
    assert payload["ok"] is False
    assert "empty" in payload["error"]


def test_extra_fields_ride_along():
    payload = answer_payload(question="q", answer="a", sources=[], extra={"partial": True})
    assert payload["partial"] is True
