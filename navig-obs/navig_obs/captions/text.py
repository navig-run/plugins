"""Words in, words out: the term fixes and the silence-hallucination filter.

Measured on the operator's own clips: Whisper translates a show's own names
inconsistently (a brand heard three ways, a world word left untranslated,
French "chat" heard as "cat"). ``fix`` maps known mis-hearings of NAMES onto
the canonical name with whole-word rules — it never rewrites what was actually
said. The rules for a show's names come from its show profile
(``captions.fixes``: ``[{"pattern", "replace", "ignoreCase"}]``, applied in
order after the generic ones here).

A vocabulary prompt was measured and dropped (2026-10-16): in French it made
Whisper keep a world word untranslated and turned "vingt-deux heures" into
"8 p.m."; in Russian it changed nothing.

``is_noise`` drops Whisper's well-known silence hallucinations ("Thank you.",
"Subtitles by …") — but only when Whisper itself doubts there was speech, so
a real "Thank you very much" from the operator is still captioned.
"""

from __future__ import annotations

import re

# Generic mis-hearings, whatever the show.
_FIXES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bin the cat\b", re.I), "in the chat"),
]


def profile_fixes() -> list[tuple[re.Pattern[str], str]]:
    """The active show profile's ``captions.fixes``, compiled (``re`` caches
    the patterns, so a caption per phrase costs no recompile)."""
    from navig_obs.show import profile as profile_mod

    return [
        (re.compile(f["pattern"], re.I if f.get("ignoreCase") else 0), f["replace"])
        for f in profile_mod.active().get("captions.fixes") or ()
    ]

# Phrases Whisper is known to invent over silence or noise.
_HALLUCINATIONS = re.compile(
    r"^(?:thank you(?: very much)?[.!]?|thanks for watching[.!]?|subtitles? by .*|"
    r"amara\.org.*|you\.?|bye[.!]?|\.+)$",
    re.I,
)
# Pure fillers: nothing to read, never worth a caption ("Hum", "Uh...").
_FILLERS = re.compile(r"^(?:h+u+m+|h+m+|u+h+|u+m+|e+u+h+|a+h+|o+h+|e+r+m*)[.!?…]*$", re.I)
MAX_CHARS = 160  # two subtitle lines at most


def fix(text: str) -> str:
    out = re.sub(r"\s+", " ", text).strip()
    for pattern, repl in (*_FIXES, *profile_fixes()):
        out = pattern.sub(repl, out)
    return out[:1].upper() + out[1:]


def is_noise(text: str, *, no_speech_prob: float = 0.0, avg_logprob: float = 0.0) -> bool:
    t = text.strip()
    if not t or re.fullmatch(r"[\W_]+", t) or _FILLERS.match(t):
        return True
    doubtful = no_speech_prob > 0.3 or avg_logprob < -1.0
    if _HALLUCINATIONS.match(t):
        return doubtful
    # Anything else: drop only when Whisper is sure it was mostly silence.
    return no_speech_prob > 0.6 and avg_logprob < -0.8


def clip(text: str, limit: int = MAX_CHARS) -> str:
    """Keep the END of a long line (the newest words matter on screen)."""
    if len(text) <= limit:
        return text
    cut = text[-limit:]
    space = cut.find(" ")
    return "…" + (cut[space + 1:] if 0 <= space < 30 else cut)
