"""Copy lint — the deterministic half of content quality.

These checks are the ones a reviewer would otherwise make by feel, written down
so they cannot be argued with at 2am:

* **The tells of generated text** — em dashes, filler vocabulary, the "not X but
  Y" construction. They are errors, not preferences: they make a publication
  read as machine output, which is exactly what the destinations police.
* **Fabrication** — invented traction, testimonials, awards, partnerships.
* **Unverified product properties** — "decentralised", "privacy-first",
  "open-source", unless the project recorded them as a verified claim. A
  *denial* ("it is not decentralised") is protected: it is often the most
  honest sentence available.
* **Canon** — the project's own confidential list and sealed names.

Every finding carries the rule id and the matched text so the UI can show the
sentence, not just "copy is bad".
"""

from __future__ import annotations

import re
from typing import Any, Iterable

BANNED_WORDS = (
    "delve", "seamless", "seamlessly", "unlock", "elevate", "empower", "empowers",
    "leverage", "journey", "tapestry", "vibrant", "robust", "game-changer",
    "game changer", "revolutionize", "revolutionise", "reimagine", "cutting-edge",
    "harness", "thrilled", "excited to share", "in today's world", "dive in",
    "let's dive", "supercharge", "paradigm shift", "synergy", "best-in-class",
    "world-class",
)

FABRICATION_PATTERNS = (
    (r"\b(?:thousands|millions|tens of thousands) of (?:users|players|citizens|members)\b",
     "fabricated traction"),
    (r"\b\d[\d,.]*\s*%\s*of\s+(?:users|players|citizens|members)\b", "fabricated statistic"),
    (r"\btrusted by\b", "fabricated endorsement"),
    (r"\baward[- ]winning\b", "unearned award claim"),
    (r"\bbacked by\b", "unverified backing claim"),
    (r"\bpartners?(?:hip)? with\b", "unverified partnership"),
    (r"\b(?:users|players|citizens) (?:say|love|agree)\b", "fabricated testimonial"),
    (r"\b(?:testimonial|review)\s*:", "fabricated testimonial"),
    (r"\b(?:winner|#1|number one)\b", "unearned ranking claim"),
)

UNVERIFIED_PROPERTIES = (
    (r"\bdecentrali[sz]ed\b", "unverified property: decentralised"),
    (r"\bprivacy[- ]first\b", "unverified property: privacy-first"),
    (r"\b(?:fully|end-to-end) encrypted\b", "unverified property: encryption"),
    (r"\bfree forever\b", "unverified promise: free forever"),
    (r"\bopen[- ]source\b", "unverified property: open-source"),
)

#: A property claim is fine when it is being DENIED.
_DENIAL_RE = re.compile(
    r"(?:\bnot|\bnever|\bno|\bisn't|\baren't|\bwasn't|\bni|\bpas|\bkein\w*|\bnicht)\s+"
    r"(?:[\w-]+\s+){0,2}$",
    re.IGNORECASE,
)

_THREE_ADJECTIVES_RE = re.compile(r"\b(\w+), (\w+) and (\w+)\b")
_RHETORICAL_RE = re.compile(r"^(?:ever |have you ever |what if |imagine )", re.IGNORECASE)
_EM_DASH = "\u2014"


def _add(findings: list[dict[str, str]], rule: str, severity: str, detail: str,
         match: str = "") -> None:
    findings.append({"rule": rule, "severity": severity, "detail": detail, "match": match})


def lint_copy(
    text: str,
    *,
    project: dict[str, Any] | None = None,
    surface: str = "article",
) -> dict[str, Any]:
    """Lint one piece of public copy. Returns findings, counts and ``ok``."""
    findings: list[dict[str, str]] = []
    body = text or ""

    if not body.strip():
        _add(findings, "empty", "error", "there is no copy to publish")
        return _result(findings)

    if _EM_DASH in body:
        _add(findings, "em-dash", "error",
             "an em dash is the most reliable tell of generated text; use a period, "
             "a comma or brackets", _EM_DASH)

    lowered = body.lower()
    for word in BANNED_WORDS:
        if word in lowered:
            _add(findings, "filler", "error", f"banned filler word: '{word}'", word)

    if re.search(r"\bnot (?:just|only|merely)\b[^.?!]{0,60}\bbut\b", lowered):
        _add(findings, "not-x-but-y", "error",
             "the 'not X but Y' construction reads as generated copy")

    for pattern, detail in FABRICATION_PATTERNS:
        for match in re.finditer(pattern, lowered):
            _add(findings, "fabrication", "error", detail, match.group(0))

    for pattern, detail in UNVERIFIED_PROPERTIES:
        for match in re.finditer(pattern, lowered):
            prefix = lowered[max(0, match.start() - 40):match.start()]
            if _DENIAL_RE.search(prefix):
                continue  # a denial is allowed and often the honest sentence
            _add(findings, "unverified-claim", "error", detail, match.group(0))

    canon = (project or {}).get("canon") or {}
    for name in canon.get("sealed_names") or []:
        if name and str(name).lower() in lowered:
            _add(findings, "canon-sealed", "error",
                 f"'{name}' is on the project's sealed list and must not appear in public copy",
                 str(name))
    for term in canon.get("confidential") or []:
        if term and str(term).lower() in lowered:
            _add(findings, "canon-confidential", "error",
                 f"'{term}' is confidential and must never be published", str(term))
    for pair in canon.get("confusable_pairs") or []:
        wrong = str(pair.get("wrong") or "")
        if wrong and wrong.lower() in lowered:
            _add(findings, "canon-vocabulary", "error",
                 f"vocabulary error: {pair.get('right')}", wrong)

    if match := _THREE_ADJECTIVES_RE.search(body):
        _add(findings, "three-adjectives", "warning",
             "a three-adjective list is a common generated pattern", match.group(0))
    if _RHETORICAL_RE.search(body.strip()):
        _add(findings, "rhetorical-opener", "warning",
             "opens with a rhetorical question instead of a fact")
    if surface in {"listing", "comment"} and re.search(r"(?m)^(?:#{1,6} |\*\*)", body):
        _add(findings, "surface-markdown", "warning",
             f"markdown structure on a '{surface}' surface usually renders badly")
    if not re.search(r"\d", body):
        _add(findings, "no-specifics", "warning",
             "no specific detail anywhere; concrete nouns and numbers read as real")

    return _result(findings)


def _result(findings: list[dict[str, str]]) -> dict[str, Any]:
    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    return {
        "ok": not errors,
        "findings": findings,
        "errors": errors,
        "warnings": warnings,
    }


def lint_texts(texts: Iterable[str], *, project: dict[str, Any] | None = None,
               surface: str = "article") -> dict[str, Any]:
    merged: list[dict[str, str]] = []
    for text in texts:
        merged.extend(lint_copy(text, project=project, surface=surface)["findings"])
    return _result(merged)
