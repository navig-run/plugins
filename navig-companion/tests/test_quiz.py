"""Companion quiz — pure logic tests (no LLM, no audio, no network)."""

from __future__ import annotations

import pytest

from navig_companion import quiz as qz


def _question(**overrides):
    base = {
        "question": "Which planet is closest to the Sun?",
        "options": ["Venus", "Mercury", "Mars", "Earth"],
        "answer": 1,
        "explanation": "Mercury orbits at the smallest mean distance from the Sun.",
    }
    base.update(overrides)
    return base


def test_parse_plain_array():
    raw = (
        '[{"question":"2+2?","options":["3","4","5","6"],"answer":1,'
        '"explanation":"Two plus two is four."}]'
    )
    questions = qz.parse_questions(raw)
    assert len(questions) == 1
    assert questions[0].answer == 1
    assert questions[0].letter == "B"
    assert questions[0].options[1] == "4"


def test_parse_fenced_array_and_object_wrapper():
    raw = """```json
    {"questions": [{"question":"Capital of France?","options":["Lyon","Paris","Nice","Lille"],"answer":"B","explanation":"Paris is the capital."}]}
    ```"""
    questions = qz.parse_questions(raw)
    assert questions[0].answer == 1
    assert questions[0].topic == ""


def test_parse_single_question_object():
    """Some models return one bare object instead of a one-item array."""
    raw = (
        '{"question":"2+2?","options":["3","4","5","6"],"answer":1,'
        '"explanation":"Two plus two is four."}'
    )
    questions = qz.parse_questions(raw)
    assert len(questions) == 1
    assert questions[0].letter == "B"


def test_parse_concatenated_objects():
    """Some models concatenate one JSON object per question."""
    raw = (
        '{"question":"2+2?","options":["3","4","5","6"],"answer":1,'
        '"explanation":"Two plus two is four."}\n'
        '{"question":"3+3?","options":["5","6","7","8"],"answer":1,'
        '"explanation":"Three plus three is six."}'
    )
    questions = qz.parse_questions(raw)
    assert len(questions) == 2
    assert [question.answer for question in questions] == [1, 1]


def test_parse_rejects_incomplete_questions():
    bad = '[{"question":"x","options":["a","b"],"answer":0,"explanation":"e"}]'
    with pytest.raises(qz.QuizError):
        qz.parse_questions(bad)


def test_parse_rejects_missing_explanation():
    bad = '[{"question":"x","options":["a","b","c","d"],"answer":0,"explanation":""}]'
    with pytest.raises(qz.QuizError):
        qz.parse_questions(bad)


@pytest.mark.parametrize(
    ("spoken", "expected"),
    [
        ("B", 1),
        ("b", 1),
        ("bee", 1),
        ("answer c", 2),
        ("option 2", 1),
        ("4", 3),
        ("I choose D", 3),
        ("it's a", 0),
    ],
)
def test_normalize_answer(spoken, expected):
    assert qz.normalize_answer(spoken) == expected


def test_normalize_answer_rejects_garbage():
    with pytest.raises(qz.AnswerError):
        qz.normalize_answer("banana")


def test_feedback_always_explains():
    question = qz.QuizQuestion(**_question())
    correct = qz.feedback(question, 1)
    assert "Correct" in correct
    assert question.explanation in correct

    wrong = qz.feedback(question, 0)
    assert "Not quite" in wrong
    assert question.explanation in wrong
    assert "Venus" in wrong and "Mercury" in wrong

    unknown = qz.feedback(question, None)
    assert "didn't catch" in unknown
    assert question.explanation in unknown


def test_generate_questions_uses_injected_llm():
    seen: list[list[dict[str, str]]] = []

    def fake_llm(messages):
        seen.append(messages)
        return (
            '[{"question":"1+1?","options":["1","2","3","4"],"answer":1,'
            '"explanation":"One plus one is two."}]'
        )

    questions = qz.generate_questions(topic="arithmetic", count=1, llm=fake_llm)
    assert len(questions) == 1
    assert "arithmetic" in seen[0][1]["content"]
    assert questions[0].topic == "arithmetic"


def test_grade_and_as_prompt():
    question = qz.QuizQuestion(**_question())
    assert qz.grade(question, 1)
    assert not qz.grade(question, 0)
    prompt = question.as_prompt()
    assert "A: Venus" in prompt and "B: Mercury" in prompt


def test_build_prompt_includes_conversation_context():
    messages = qz.build_prompt(topic="our chat", context="user: why did the orb go silent?\nassistant: WebView2 rejected the MP3.")
    user = messages[1]["content"]
    assert "THIS recent conversation" in user
    assert "WebView2 rejected the MP3" in user


def test_as_context_trims_to_tail():
    from navig_companion import conversations as conv

    text = "x" * 7000
    trimmed = conv.as_context(text, max_chars=100)
    assert len(trimmed) == 100
    assert trimmed == text[-100:]
