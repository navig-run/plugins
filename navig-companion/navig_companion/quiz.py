"""Quiz engine — LLM-composed multiple-choice questions, spoken and graded.

Pure logic lives here (no I/O, no audio) so it can be tested and reused by any
surface: the CLI, Echo, or a Telegram conversation. The LLM is injected as a
``callable(messages) -> str`` so tests never touch a provider.

The contract with the model is deliberately strict: one JSON array of objects
with exactly four options, an answer, and an explanation. A wrong explanation is
worse than no question, so every field is validated before the quiz starts.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable

LETTERS = ("A", "B", "C", "D")

#: Fun, pub-quiz categories. The default quiz draws from these — not from code,
#: NAVIG internals, or the conversation the operator happens to be in.
FUN_CATEGORIES = (
    "world history",
    "geography and countries",
    "movies and TV",
    "music",
    "sports",
    "science and nature",
    "animals",
    "art and literature",
    "food and drink",
    "famous people",
    "inventions and discoveries",
    "space",
)

#: Spoken / written ways people answer A–D. Letter words come before bare
#: letters so a transcript like "bee" maps cleanly.
_LETTER_WORDS = {
    "a": 0,
    "ay": 0,
    "b": 1,
    "bee": 1,
    "be": 1,
    "c": 2,
    "see": 2,
    "sea": 2,
    "d": 3,
    "dee": 3,
}
_NUMBER_WORDS = {"1": 0, "one": 0, "2": 1, "two": 1, "3": 2, "three": 2, "4": 3, "four": 3}


class QuizError(RuntimeError):
    """The model returned something that is not a usable quiz."""


class AnswerError(ValueError):
    """The user's answer could not be mapped to A–D."""


@dataclass
class QuizQuestion:
    question: str
    options: list[str]
    answer: int  # 0..3
    explanation: str
    topic: str = ""
    difficulty: str = "medium"

    @property
    def letter(self) -> str:
        return LETTERS[self.answer]

    def as_prompt(self) -> str:
        return f"{self.question} " + "; ".join(
            f"{LETTERS[i]}: {option}" for i, option in enumerate(self.options)
        )


def build_prompt(
    *,
    topic: str = "general knowledge",
    count: int = 3,
    difficulty: str = "medium",
    lang: str = "en",
    context: str | None = None,
) -> list[dict[str, str]]:
    """The messages sent to the model. One JSON array, nothing else."""
    language = {"en": "English", "fr": "French", "ru": "Russian"}.get(lang, lang)
    if topic.strip().lower() in ("", "general knowledge", "fun"):
        import random

        topic = random.choice(FUN_CATEGORIES)
    system = (
        "You write fun, general-knowledge multiple-choice quiz questions for a "
        "pub-style quiz game. Reply with ONLY valid JSON — no markdown fence, no "
        "prose. Each item: "
        '{"question": str, "options": [4 strings], "answer": 0-3, '
        '"explanation": str}. '
        "Ask who did what and when, which country/city, what color, who won, "
        "which animal/film/invention — the kind of question people enjoy at a "
        "table. NEVER ask about programming, software, AI, NAVIG, plugins, APIs, "
        "git, or the conversation itself unless the topic explicitly says so. "
        "The explanation must say WHY the correct answer is correct and, where "
        "useful, why the strongest distractor is wrong. Exactly one defensible "
        "answer; never use 'all of the above'."
    )
    user = (
        f"Compose {max(1, min(int(count), 20))} {difficulty} multiple-choice "
        f"questions about {topic}, written in {language}. "
        "Return a JSON array only."
    )
    if context:
        user += (
            "\n\nBase the questions on THIS recent conversation between the operator "
            "and NAVIG — test understanding of what was discussed, decisions, causes "
            "and outcomes. Do not ask about the quiz itself. Only use facts present "
            f"in the excerpt:\n\n{context.strip()[:6000]}"
        )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _collect_payload(text: str) -> list[Any]:
    """Every JSON value in the reply, flattened into question objects.

    Models routinely return one object per question, concatenate two objects, or
    wrap the array in prose. Decoding each top-level JSON value with
    ``raw_decode`` survives all three without guessing at brackets inside option
    strings.
    """
    decoder = json.JSONDecoder()
    values: list[Any] = []
    index = 0
    while index < len(text):
        starts = [pos for pos in (text.find("{", index), text.find("[", index)) if pos >= 0]
        if not starts:
            break
        start = min(starts)
        try:
            value, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            index = start + 1
            continue
        values.append(value)
        index = end

    payload: list[Any] = []
    for value in values:
        if isinstance(value, list):
            payload.extend(value)
        elif isinstance(value, dict):
            if "question" in value and "options" in value:
                payload.append(value)
            else:
                nested = value.get("questions") or value.get("items") or []
                if isinstance(nested, list):
                    payload.extend(nested)
    return payload


def parse_questions(
    raw: str, *, topic: str = "", difficulty: str = "medium"
) -> list[QuizQuestion]:
    """Parse a model reply into validated questions.

    Accepts a bare array, an object with ``questions``, or a fenced JSON block.
    Raises ``QuizError`` with a human-readable reason when the reply cannot be
    trusted — never silently returns a partial/incorrect quiz.
    """
    text = _strip_fence(raw)
    payload = _collect_payload(text)
    if not payload:
        raise QuizError("the model did not return JSON")

    questions: list[QuizQuestion] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "").strip()
        options_raw = item.get("options")
        explanation = str(item.get("explanation") or "").strip()
        if not question or not isinstance(options_raw, list) or len(options_raw) != 4:
            continue
        options = [str(option).strip() for option in options_raw]
        if any(not option for option in options):
            continue
        try:
            answer = answer_index(item.get("answer"))
        except AnswerError:
            continue
        if not explanation:
            continue
        questions.append(
            QuizQuestion(
                question=question,
                options=options,
                answer=answer,
                explanation=explanation,
                topic=topic,
                difficulty=difficulty,
            )
        )

    if not questions:
        raise QuizError(
            "no question passed validation (need 4 options, an answer, and an explanation)"
        )
    return questions


def answer_index(value: Any) -> int:
    """Map an answer from the model or the user to 0..3.

    Accepts an int (0-based), a letter ("B"), a spoken letter ("bee"), a word
    ("answer c"), or a 1-based digit.
    """
    if isinstance(value, bool):
        raise AnswerError("boolean is not an answer")
    if isinstance(value, int):
        if 0 <= value <= 3:
            return value
        if value == 4:
            return 3
        raise AnswerError(f"answer out of range: {value}")
    if value is None:
        raise AnswerError("answer missing")
    return normalize_answer(str(value))


def normalize_answer(text: str) -> int:
    """Best-effort mapping of a typed/spoken answer to an option index."""
    cleaned = re.sub(r"[^a-zA-Z0-9 ]", " ", text or "").strip().lower()
    if not cleaned:
        raise AnswerError("empty answer")
    words = cleaned.split()
    # "option b", "answer is c", "i choose d"
    for marker in ("answer", "option", "choose", "chose", "pick"):
        if marker in words:
            idx = words.index(marker)
            following = [w for w in words[idx + 1 :] if w not in ("is", "the", "a", "an")]
            if following:
                nxt = following[0]
                if nxt in _NUMBER_WORDS:
                    return _NUMBER_WORDS[nxt]
                if nxt in _LETTER_WORDS:
                    return _LETTER_WORDS[nxt]
    # A trailing bare letter is the most common spoken form.
    for word in reversed(words):
        if word in _LETTER_WORDS:
            return _LETTER_WORDS[word]
    compact = " ".join(words)
    if compact in _LETTER_WORDS:
        return _LETTER_WORDS[compact]
    if compact in _NUMBER_WORDS:
        return _NUMBER_WORDS[compact]
    for word in words:
        if word in _NUMBER_WORDS:
            return _NUMBER_WORDS[word]
        if word in _LETTER_WORDS:
            return _LETTER_WORDS[word]
    raise AnswerError(f"could not understand an A–D answer in {text!r}")


def grade(question: QuizQuestion, answer: int) -> bool:
    return answer == question.answer


def feedback(question: QuizQuestion, answer: int | None) -> str:
    """The spoken/printed line after an answer. Always includes the why."""
    correct = f"{LETTERS[question.answer]}, {question.options[question.answer]}"
    if answer is None:
        return f"I didn't catch an A–D answer. The correct answer is {correct}. {question.explanation}"
    if answer == question.answer:
        return f"Correct — {correct}. {question.explanation}"
    return (
        f"Not quite. You picked {LETTERS[answer]}, {question.options[answer]}; "
        f"the correct answer is {correct}. {question.explanation}"
    )


def generate_questions(
    *,
    topic: str = "general knowledge",
    count: int = 3,
    difficulty: str = "medium",
    lang: str = "en",
    context: str | None = None,
    llm: Callable[[list[dict[str, str]]], str] | None = None,
) -> list[QuizQuestion]:
    """Ask the LLM for questions and validate the reply."""
    if llm is None:
        llm = _default_llm
    raw = llm(build_prompt(topic=topic, count=count, difficulty=difficulty, lang=lang, context=context))
    return parse_questions(raw, topic=topic, difficulty=difficulty)


def _default_llm(messages: list[dict[str, str]]) -> str:
    """Core LLM seam. Imported lazily so importing this module stays cheap."""
    from navig.llm.generate import run_llm

    result = run_llm(messages=messages, mode="chat", temperature=0.7, max_tokens=2000)
    return result.content


