"""Vibe engine: intent/occasion signals, selection, feedback store and safety (hermetic)."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from navig_youtube_music import vibe


def test_sad_selects_comfort_not_sad_songs():
    intent = vibe.classify_intent("I'm sad today")
    assert intent["intent"] == "comfort"
    assert "matched:" in " ".join(intent["evidence"])


def test_uplift_request_wins_over_sad():
    intent = vibe.classify_intent("I am sad, make me happier")
    assert intent["intent"] == "cheer_up"
    assert intent["confidence"] > 0.9


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("cheer me up", "cheer_up"),
        ("мне грустно", "comfort"),
        ("сделай веселее", "cheer_up"),
        ("je suis triste", "comfort"),
        ("rends moi heureux", "cheer_up"),
        ("put on some cyberpunk focus music", "focus_creative"),
        ("I need deep work, no lyrics", "focus_deep"),
        ("play christmas music", "festive"),
        ("surprise me with something new", "discovery"),
    ],
)
def test_intent_lexicon_multilingual(text, expected):
    assert vibe.classify_intent(text)["intent"] == expected


def test_working_flag_without_mood_words_is_focus():
    intent = vibe.classify_intent("put something on", working=True)
    assert intent["intent"] == "focus_deep"
    assert intent["source"] == "working-flag"


def test_no_signals_yields_empty_intent():
    assert vibe.classify_intent("hello")["intent"] == ""


@pytest.mark.parametrize(
    ("moment", "period", "holiday"),
    [
        (datetime(2026, 10, 21, 23, 0), "night", ""),
        (datetime(2026, 10, 21, 3, 0), "late_night", ""),
        (datetime(2026, 10, 21, 8, 0), "morning", ""),
        (datetime(2026, 12, 20, 12, 0), "afternoon", "holiday_christmas"),
        (datetime(2026, 12, 31, 20, 0), "evening", "holiday_new_year"),
        (datetime(2026, 10, 31, 20, 0), "evening", "holiday_halloween"),
        (datetime(2026, 2, 14, 20, 0), "evening", "holiday_valentine"),
    ],
)
def test_occasion_detection(moment, period, holiday):
    occasion = vibe.detect_occasion(moment)
    assert occasion["period"] == period
    assert occasion["holiday"] == holiday
    assert occasion["evidence"]


def test_occasion_bias_prefers_festive_on_christmas():
    selection = vibe.select(
        {
            "intent": {"intent": "", "confidence": 0.0, "evidence": []},
            "occasion": vibe.detect_occasion(datetime(2026, 12, 20, 12, 0)),
            "behaviour": {"restless": False, "evidence": []},
        }
    )
    assert selection["intent"] == "festive"


def test_occasion_bias_chooses_wind_down_at_night():
    selection = vibe.select(
        {
            "intent": {"intent": "", "confidence": 0.0, "evidence": []},
            "occasion": vibe.detect_occasion(datetime(2026, 10, 21, 23, 30)),
            "behaviour": {"restless": False, "evidence": []},
        }
    )
    assert selection["intent"] == "wind_down"


def test_restless_behaviour_flips_comfort_to_cheer():
    signals = {
        "intent": {"intent": "comfort", "confidence": 0.9, "evidence": ["matched: sad"]},
        "occasion": vibe.detect_occasion(datetime(2026, 10, 21, 14, 0)),
        "behaviour": {
            "restless": True,
            "skip_ratio": 0.7,
            "evidence": ["7 of 10 tracks skipped in under 25 s"],
        },
    }
    selection = vibe.select(signals)
    assert selection["intent"] == "cheer_up"
    assert "switched" in selection["reason"]


def test_explicit_intent_and_seed_override():
    selection = vibe.select(
        {
            "intent": {"intent": "", "confidence": 0.0, "evidence": []},
            "occasion": vibe.detect_occasion(datetime(2026, 10, 21, 14, 0)),
            "behaviour": {"restless": False, "evidence": []},
        },
        intent_override="focus_creative",
        seed_override="my own seed",
    )
    assert selection["intent"] == "focus_creative"
    assert selection["seed"] == "my own seed"


def test_feedback_penalises_a_skipped_recipe_seed():
    data = {
        "version": 1,
        "recipes": {"cheer_up": {"starts": 2, "likes": 0, "skips": 2}},
        "seeds": {"Daft Punk Get Lucky": {"plays": 3, "skips": 3}},
        "history": [],
        "session": {},
    }
    selection = vibe.select(
        {
            "intent": {"intent": "cheer_up", "confidence": 0.9, "evidence": ["cheer"]},
            "occasion": vibe.detect_occasion(datetime(2026, 10, 21, 14, 0)),
            "behaviour": {"restless": False, "evidence": []},
        },
        store=data,
    )
    assert selection["seed"] != "Daft Punk Get Lucky"
    assert selection["feedback_score"] < 1.0


def test_recent_seed_is_avoided_when_possible():
    history = [
        {"at": "x", "intent": "cheer_up", "recipe": "cheer_up", "seed": seed, "feedback": ""}
        for seed in list(vibe.RECIPES["cheer_up"]["seeds"])[:3]
    ]
    data = {"version": 1, "recipes": {}, "seeds": {}, "history": history, "session": {}}
    selection = vibe.select(
        {
            "intent": {"intent": "cheer_up", "confidence": 0.9, "evidence": ["cheer"]},
            "occasion": vibe.detect_occasion(datetime(2026, 10, 21, 14, 0)),
            "behaviour": {"restless": False, "evidence": []},
        },
        store=data,
    )
    assert selection["seed"] not in {row["seed"] for row in history}


def test_behaviour_skip_ratio_from_events():
    events = [
        {"type": "track_changed", "timestamp": "2026-10-21T10:00:00Z", "data": {}},
        {"type": "track_changed", "timestamp": "2026-10-21T10:00:10Z", "data": {}},
        {"type": "track_changed", "timestamp": "2026-10-21T10:04:00Z", "data": {}},
        {"type": "track_changed", "timestamp": "2026-10-21T10:04:12Z", "data": {}},
    ]
    behaviour = vibe.detect_behaviour(events)
    assert behaviour["skip_ratio"] == 0.67
    assert behaviour["restless"] is True


def test_feedback_store_round_trip_and_forget(tmp_path):
    store = vibe.FeedbackStore(tmp_path / "vibe.json")
    store.record_start(intent="cheer_up", recipe="cheer_up", seed="seed a",
                       at="2026-10-21T10:00:00Z")
    store.record_feedback("like", at="2026-10-21T10:05:00Z")
    summary = store.summary()
    assert summary["recipes"]["cheer_up"]["likes"] == 1
    assert summary["seeds"]["seed a"]["likes"] == 1
    assert summary["history"][-1]["feedback"] == "like"
    store.start_session(intent="cheer_up", recipe="cheer_up", seed="seed a",
                        at="2026-10-21T10:00:00Z", duration_s=3600)
    assert store.session()["duration_s"] == 3600
    ended = store.end_session()
    assert ended["seed"] == "seed a"
    assert store.session() == {}
    forgotten = store.forget()
    assert forgotten["forgotten"] is True
    assert store.load()["history"] == []


def test_feedback_without_a_start_is_rejected(tmp_path):
    store = vibe.FeedbackStore(tmp_path / "vibe.json")
    with pytest.raises(LookupError):
        store.record_feedback("skip", at="2026-10-21T10:00:00Z")


def test_parse_duration_forms():
    assert vibe.parse_duration("90m") == 5400
    assert vibe.parse_duration("1h30m") == 5400
    assert vibe.parse_duration("60") == 3600  # plain numbers are minutes
    assert vibe.parse_duration("") == 0
    with pytest.raises(ValueError):
        vibe.parse_duration("soon")
    assert vibe.parse_duration("99h") == 12 * 3600


def test_explain_document_contains_signals_why_and_safety():
    signals = vibe.compute_signals("make me happier", [], now=datetime(2026, 10, 21, 14, 0))
    selection = vibe.select(signals)
    document = vibe.explain_document(signals, selection, dry_run=True)
    assert document["selection"]["intent"] == "cheer_up"
    assert document["why"]
    assert "no microphone" in document["safety"]
    assert document["dry_run"] is True
    assert set(document["signals"]) >= {"intent", "occasion", "behaviour"}


def test_catalogue_recipes_are_typed():
    assert len(vibe.RECIPES) >= 8
    for recipe in vibe.RECIPES.values():
        assert recipe["seeds"]
        assert recipe["label"]
        assert "energy" in recipe
    # Stored JSON is valid and matches the loaded catalogue.
    assert json.loads(vibe._RECIPES_PATH.read_text(encoding="utf-8"))["schema_version"] == "1.0"


# ── v1.5.3: explain output is de-duplicated and the seed score is the seed's ──


def _cheer_signals():
    return vibe.compute_signals("make me happier", [], now=datetime(2026, 10, 21, 10, 0))


def test_explain_why_lines_are_unique():
    signals = _cheer_signals()
    selection = vibe.select(signals)
    document = vibe.explain_document(signals, selection, dry_run=True)
    assert len(document["why"]) == len(set(document["why"]))
    assert sum(line.startswith("matched:") for line in document["why"]) == 1


def test_selection_reason_does_not_repeat_the_intent_evidence():
    signals = _cheer_signals()
    selection = vibe.select(signals)
    assert selection["reason"] == "your words selected cheer_up"
    assert not selection["reason"].startswith("matched:")


def test_seed_score_is_the_chosen_seeds_own_score():
    signals = _cheer_signals()
    selection = vibe.select(signals)
    ranked = {row["seed"]: row["score"] for row in selection["seed_ranked"]}
    assert selection["seed_score"] == ranked[selection["seed"]]
    document = vibe.explain_document(signals, selection, dry_run=True)
    seed_line = next(line for line in document["why"] if line.startswith("seed chosen:"))
    assert f"{selection['seed_score']:g}" in seed_line


def test_forced_intent_reason_is_distinct():
    signals = _cheer_signals()
    selection = vibe.select(signals, intent_override="focus_creative")
    assert selection["reason"] == "forced recipe: focus_creative"


def test_occasion_only_selection_says_so():
    signals = vibe.compute_signals("", [], now=datetime(2026, 10, 21, 23, 30))
    selection = vibe.select(signals)
    assert selection["reason"].startswith("no mood words; local occasion suggested")
