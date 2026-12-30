"""A daily brief: one question per topic, one readable document.

A brief is deliberately not a fresh research project: each topic is a normal delegation (search by
default, Deep Research on request), and the answers are assembled into one dated Markdown file with
the sources kept per section. That makes a morning document an agent can generate, a human can read
in Typora, and a scheduler can run unattended.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_RESEARCH_PREFIX = re.compile(r"^(research|deep):\s*", re.I)
_LOCALES = Path(__file__).parent / "locales"
#: The title line a model was asked for: a Markdown heading, or a whole line in bold.
_TITLE_LINE = re.compile(r"^(?:#{1,6}\s+(?P<heading>.+?)|\*\*(?P<bold>[^*]+)\*\*)\s*$")


def operator_language() -> str | None:
    """The language set in NAVIG (``user.language``), or ``None`` to follow each topic's own."""
    try:
        from navig.core.language import resolve_language  # noqa: PLC0415 - standalone has no navig
    except ImportError:
        return None
    return resolve_language()


@lru_cache(maxsize=None)
def _words(code: str) -> dict[str, str]:
    return json.loads((_LOCALES / f"{code}.json").read_text(encoding="utf-8"))


def words(language: str | None) -> dict[str, str]:
    """The document's own words in *language* (a name or a code); English when there are none."""
    code = None
    if language:
        try:
            from navig.core.language import language_code  # noqa: PLC0415

            code = language_code(language)
        except ImportError:
            pass
    return {**_words("en"), **(_words(code) if code and (_LOCALES / f"{code}.json").is_file() else {})}


def source_headings() -> set[str]:
    """What the sources line can be called, in every language the brief is written in."""
    return {_words(path.stem)["sources"] for path in _LOCALES.glob("*.json")}


def answer_note(language: str | None) -> str:
    """What to add to a topic so the answer, and its title, come back in *language*.

    A prompt that names no language is answered in the language of the topic, so topics noted down in
    English gave an English brief to an operator who had set another language.
    """
    if not language:
        return ""
    return (f"Write the whole answer in {language}, whatever language the topic or the sources are in. "
            f"Start with one line: a short title for this topic in {language}, at most eight words, "
            "as a Markdown heading (##).")


def split_title(content: str) -> tuple[str, str]:
    """``(title, rest)`` of an answer to :func:`answer_note`; no title when the model gave none."""
    first, _, rest = str(content or "").strip().partition("\n")
    match = _TITLE_LINE.match(first.strip())
    if not match or not rest.strip():
        return "", str(content or "").strip()
    title = re.sub(r"\s*\[\d+\]", "", match["heading"] or match["bold"]).strip("*# ").rstrip(":. ")
    return (title, rest.strip()) if 0 < len(title) <= 120 else ("", str(content).strip())


def parse_topics(text: str) -> list[dict[str, str]]:
    """Read topics from a Markdown list (``- …`` / ``* …`` / ``1. …`` / ``## …``)."""
    topics: list[dict[str, str]] = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("```") or line.startswith("<!--"):
            continue
        match = re.match(r"^(?:[-*+]|\d+[.)])\s+(?P<body>.+)$", line)
        body = match.group("body") if match else None
        if body is None:
            continue
        kind = "article"
        if _RESEARCH_PREFIX.search(body):
            kind = "research"
            body = _RESEARCH_PREFIX.sub("", body)
        body = body.strip()
        if body:
            topics.append({"topic": body, "kind": kind})
    return topics


def _as_link(source: Any) -> str:
    """One source as a Markdown link; a bare URL is labelled with its host."""
    if isinstance(source, dict):
        url = str(source.get("url") or source.get("uri") or "").strip()
        title = " ".join(str(source.get("title") or "").split())
    else:
        url, title = str(source).strip(), ""
    if not url.startswith(("http://", "https://")):
        return title or url
    title = title if title and title != url else urlparse(url).netloc
    label = title.replace("[", "(").replace("]", ")")
    return f"[{label}]({url.replace('(', '%28').replace(')', '%29').replace(' ', '%20')})"


def brief_markdown(date: str | None, items: list[dict[str, Any]], *, language: str | None = None) -> str:
    """Assemble the dated brief: one section per answered topic, sources under each.

    ``date`` is the brief's stamp and the ONLY caller passes the target day positionally
    (``brief_markdown(stamp, items)``). The parameter used to be named ``topic`` with a
    keyword-only ``date`` default that no caller ever passed — so every brief was stamped
    with *today* even when written for a requested day (the file is named for that day,
    which is how the mismatch went unnoticed).

    An item's ``title`` heads its section when there is one, else the topic as it was written.
    """
    stamp = date or datetime.now().strftime("%Y-%m-%d")
    say = words(language)
    lines = [f"# {say['title'].format(date=stamp)}", "", f"_{say['intro'].format(count=len(items))}_", ""]
    for index, item in enumerate(items, start=1):
        lines.append(f"## {index}. {item.get('title') or item.get('topic') or 'topic'}")
        lines.append("")
        # Say who really answered: a fallback is not Deep Research.
        fallback = str(item.get("provider") or "").replace("-", "_")
        kind = say[fallback] if fallback in ("google", "web", "web_results") else (
            say["research"] if item.get("kind") == "research" else say["search"])
        lines.append(f"_{kind}_")
        lines.append("")
        lines.append(str(item.get("content") or f"_{say['no_answer']}_").strip())
        # Numbered, because the answers cite them as [1], [2].
        sources = [_as_link(source) for source in item.get("sources") or []]
        if sources:
            lines += ["", f"**{say['sources']}**", ""]
            lines += [f"{n}. {source}" for n, source in enumerate(sources[:10], start=1)]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
