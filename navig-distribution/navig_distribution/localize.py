"""Localisation validation against the project's own glossary.

Machine translation is easy to produce and hard to trust. The glossary is the
one artefact that makes a locale reviewable: it records, per term, the approved
translation, the spellings a translator must never produce, and the notes that
explain why (RU «отчёт» not «доказательство»; FR « l'Âme » not « le Soul »).

This module reads that glossary (the real one, shipped as seed data) and rejects
copy that breaks it. It is deterministic and needs no model.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

SUPPORTED = ("en", "fr", "ru", "de")

#: Character limits the destinations and the project's own copy rules impose.
LIMITS = {
    "headline60": 60,
    "summary160": 160,
    "description260": 260,
    "subtitle": 120,
}

_DATA = Path(__file__).parent / "data" / "seed" / "glossary.json"


def load_glossary(path: Path | None = None) -> dict[str, Any]:
    """Load the glossary; an unreadable file yields an empty glossary + a note.

    Refusing to review is worse than reviewing less: the caller still gets the
    transferable rules and is told what it could not check.
    """
    target = Path(path) if path else _DATA
    note = None
    terms: list[dict[str, Any]] = []
    rules: dict[str, Any] = {}
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
        terms = payload.get("terms") or []
        rules = payload.get("rules") or {}
    except (OSError, ValueError) as exc:
        note = f"glossary unavailable at {target}: {exc}"
    return {
        "terms": [t for t in terms if isinstance(t, dict) and t.get("en")],
        "rules": rules,
        "source": str(target),
        "note": note,
        "size": len(terms),
    }


def _compiled(patterns: list[Any]) -> list[tuple[re.Pattern[str], str]]:
    out: list[tuple[re.Pattern[str], str]] = []
    for entry in patterns:
        pattern = entry.get("pattern") if isinstance(entry, dict) else entry
        if not isinstance(pattern, str):
            continue
        try:
            out.append((re.compile(pattern), pattern))
        except re.error:
            continue
    return out


def validate_locale(
    text: str,
    locale: str,
    glossary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check one piece of copy against the glossary for ``locale``."""
    glossary = glossary or load_glossary()
    findings: list[dict[str, str]] = []
    notes: list[str] = []
    body = text or ""

    if locale not in SUPPORTED:
        return {"ok": False, "findings": [{"severity": "error", "rule": "locale",
                                           "detail": f"unsupported locale: {locale}", "match": locale}],
                "notes": ["supported locales: " + ", ".join(SUPPORTED)]}
    if locale == "en":
        return {"ok": True, "findings": [], "notes": ["English is the source locale"]}

    locale_rules = (glossary.get("rules") or {}).get(locale) or {}
    for regex, pattern in _compiled(list(locale_rules.get("forbid") or [])):
        for match in regex.finditer(body):
            findings.append({
                "severity": "error",
                "rule": f"locale-{locale}",
                "detail": locale_rules.get("why") or "forbidden construction for this locale",
                "match": match.group(0),
            })

    for term in glossary.get("terms") or []:
        forbid = (term.get("forbid") or {}).get(locale) or []
        for regex, _pattern in _compiled(list(forbid)):
            for match in regex.finditer(body):
                findings.append({
                    "severity": "error",
                    "rule": "forbidden-spelling",
                    "detail": f"'{term.get('en')}' must be written '{term.get(locale) or term.get('en')}'"
                              + (f" — {term['note']}" if term.get("note") else ""),
                    "match": match.group(0),
                })
        # An English term left untranslated where the glossary has a translation.
        english = str(term.get("en") or "")
        translation = str(term.get(locale) or "")
        if term.get("keep") or not translation or translation == english:
            continue
        if len(english) < 4:
            continue
        if re.search(rf"\b{re.escape(english)}\b", body):
            findings.append({
                "severity": "warning",
                "rule": "untranslated-term",
                "detail": f"'{english}' left untranslated; the {locale} term is '{translation}'",
                "match": english,
            })

    if re.search(r"\b(?:the|and|with|your|this|that|from)\b", body, re.IGNORECASE) and locale != "en":
        english_words = len(re.findall(r"\b(?:the|and|with|your|this|that|from)\b", body, re.IGNORECASE))
        if english_words >= 3:
            findings.append({"severity": "warning", "rule": "looks-untranslated",
                             "detail": "the copy still reads as English", "match": ""})

    if glossary.get("note"):
        notes.append(glossary["note"])
    if locale == "de":
        notes.append("no German glossary rows exist yet: only transferable rules were applied")

    errors = [f for f in findings if f["severity"] == "error"]
    return {"ok": not errors, "findings": findings, "notes": notes}


def check_limits(field: str, value: str) -> dict[str, Any]:
    """Code-point length check for a field with a published limit."""
    limit = LIMITS.get(field)
    length = len([*(value or "")])
    if limit is None:
        return {"ok": True, "field": field, "length": length, "limit": None}
    return {"ok": length <= limit, "field": field, "length": length, "limit": limit}
