"""Who speaks, in which language: the stage's language picks the character's voice.

The scene collection names its language — ``MY SHOW (ru)``,
``MY SHOW MOBILE (fr)`` — so a line said while the Russian stage is
loaded is spoken in Russian, by the Russian voice, with Russian pronunciation
(navig-audio's lexicon, via ``navig voice speak --lang``).

One :class:`Voice` per language, from navig config ``obs.show.say_voices``
(``{"ru": {"provider": "elevenlabs", "voice": "<id>", "style": "…",
"fx": "pitch=+2,tempo=1.08", "fallback": [{"provider": "mimo", …}]}}``) over
:func:`defaults` — the show profile's ``voices`` (each with the profile's
``character.style`` note for its language), else the free Edge voice.

**A line is never silent because one engine failed.** :func:`chain` gives the
voice, then its ``fallback`` voices, then the language's free Edge voice
(:data:`SAFETY`, no key, no quota) — a spent quota, a dead key or a network
blip falls through to the next instead of a card without a voice.

``fx`` is the character's colour, applied to the clip after synthesis:

* ``pitch=<semitones>`` — up (+) or down (−), the speed kept;
* ``tempo=<factor>`` — faster (>1) or slower (<1), the pitch kept.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

LANGS = ("en", "fr", "ru")
DEFAULT_LANG = "en"

_COLLECTION_LANG = re.compile(r"\((en|fr|ru)\)\s*$", re.IGNORECASE)

@dataclass(frozen=True)
class Voice:
    provider: str
    voice: str | None = None
    style: str | None = None
    fx: str | None = None
    fallback: tuple[Voice, ...] = ()

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "provider": self.provider,
            "voice": self.voice,
            "style": self.style,
            "fx": self.fx,
        }
        if self.fallback:
            out["fallback"] = [f.to_json() for f in self.fallback]
        return out

    def label(self) -> str:
        return f"{self.provider}/{self.voice or 'default'}"


# The last resort of every language: free, keyless, no quota (Edge neural).
SAFETY: dict[str, Voice] = {
    "en": Voice("edge", "en-US-GuyNeural"),
    "fr": Voice("edge", "fr-FR-HenriNeural"),
    "ru": Voice("edge", "ru-RU-DmitryNeural"),
}

def defaults(prof: Any = None) -> dict[str, Voice]:
    """The voices a profile ships (``voices``; the style note from
    ``character.style``), each language's free Edge voice otherwise.

    MiMo is English-only in practice (measured 2026-10-16: its French slurs and
    its Russian is unintelligible), which is why a profile names its English
    voice and lets French and Russian fall to Edge unless it says otherwise."""
    if prof is None:
        from navig_obs.show import profile as profile_mod

        prof = profile_mod.active()
    out = dict(SAFETY)
    styles = prof.get("character.style") or {}
    for lang, entry in (prof.get("voices") or {}).items():
        code = norm_lang(str(lang))
        if not code or not isinstance(entry, Mapping):
            continue
        base = {"style": styles.get(code)} if styles.get(code) and "style" not in entry else {}
        v = _voice({**base, **entry}, None)
        if v is not None:
            out[code] = v
    return out


def lang_of(collection: str | None) -> str | None:
    """``MY SHOW (ru)`` → ``ru``; no language suffix → None."""
    m = _COLLECTION_LANG.search(collection or "")
    return m.group(1).lower() if m else None


def norm_lang(lang: str | None) -> str | None:
    code = (lang or "").strip().lower().split("-")[0]
    return code if code in LANGS else None


def _voice(raw: Any, base: Voice | None) -> Voice | None:
    if not isinstance(raw, Mapping):
        return base
    provider = str(raw.get("provider") or (base.provider if base else "")).strip()
    if not provider:
        return base

    def opt(key: str) -> str | None:
        if key in raw:
            v = raw.get(key)
            return str(v).strip() or None if v is not None else None
        # A different provider never inherits the old provider's voice id —
        # nor its style note, which was written for that engine.
        if base is None or (key in ("voice", "style") and provider != base.provider):
            return None
        return getattr(base, key)

    fallback: tuple[Voice, ...] = ()
    if isinstance(raw.get("fallback"), list):
        fallback = tuple(
            v for v in (_voice(f, None) for f in raw["fallback"]) if v is not None
        )
    elif base is not None and provider == base.provider:
        fallback = base.fallback
    return Voice(provider, opt("voice"), opt("style"), opt("fx"), fallback)


def cast_defaults(member: Mapping[str, Any]) -> dict[str, Voice]:
    """A cast member's voices (its ``voices``, its ``style`` note), each language
    it does not name on the free Edge voice — never on the host's voice, which
    may be another character entirely."""
    out = dict(SAFETY)
    styles = member.get("style") or {}
    for lang, entry in (member.get("voices") or {}).items():
        code = norm_lang(str(lang))
        if not code or not isinstance(entry, Mapping):
            continue
        base = {"style": styles.get(code)} if styles.get(code) and "style" not in entry else {}
        v = _voice({**base, **entry}, None)
        if v is not None:
            out[code] = v
    return out


def table(raw: Any = None, base: Mapping[str, Voice] | None = None) -> dict[str, Voice]:
    """The per-language voices: config (a mapping or its JSON text) over ``base``
    (default: the host's :func:`defaults`)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else None
        except ValueError:
            raw = None
    out = dict(base) if base is not None else defaults()
    if isinstance(raw, Mapping):
        for lang, entry in raw.items():
            code = norm_lang(str(lang))
            if code:
                v = _voice(entry, out.get(code))
                if v is not None:
                    out[code] = v
    return out


def resolve(
    lang: str,
    voices: Mapping[str, Voice],
    *,
    provider: str | None = None,
    voice: str | None = None,
) -> Voice:
    """The voice for ``lang``; ``--provider``/``--voice`` override it for one line."""
    base = voices.get(lang) or voices.get(DEFAULT_LANG) or SAFETY[DEFAULT_LANG]
    if provider and provider != base.provider:
        # One line on another engine: the language's own voice becomes its
        # first fallback, so a bad --provider still speaks.
        return Voice(provider, voice, None, base.fx, (base, *base.fallback))
    if voice:
        return replace(base, voice=voice)
    return base


def chain(v: Voice, lang: str) -> list[Voice]:
    """Who tries, in order: the voice, its fallbacks, then the free Edge voice."""
    out = [v, *v.fallback]
    safety = SAFETY.get(lang) or SAFETY[DEFAULT_LANG]
    if not any(x.provider == safety.provider and x.voice == safety.voice for x in out):
        out.append(safety)
    return out


# ── fx: the voice's character ───────────────────────────────────────────────
_FX_ITEM = re.compile(r"^\s*(pitch|tempo)\s*=\s*([+-]?\d+(?:\.\d+)?)\s*$", re.I)
PITCH_LIMIT = 6.0  # semitones either way — past that it is a chipmunk
TEMPO_RANGE = (0.75, 1.35)


def parse_fx(spec: str | None) -> dict[str, float]:
    """``"pitch=+2,tempo=1.08"`` → ``{"pitch": 2.0, "tempo": 1.08}``.

    Raises ValueError on anything else, so a typo is loud, not a silent no-op.
    """
    out: dict[str, float] = {}
    for item in (spec or "").split(","):
        if not item.strip():
            continue
        m = _FX_ITEM.match(item)
        if not m:
            raise ValueError(f"fx '{item.strip()}': expected pitch=<semitones> or tempo=<factor>")
        out[m.group(1).lower()] = float(m.group(2))
    if abs(out.get("pitch", 0.0)) > PITCH_LIMIT:
        raise ValueError(f"fx pitch must be within ±{PITCH_LIMIT:g} semitones")
    lo, hi = TEMPO_RANGE
    if not lo <= out.get("tempo", 1.0) <= hi:
        raise ValueError(f"fx tempo must be within {lo:g}–{hi:g}")
    return out


def fx_filter(spec: str | None, sample_rate: int) -> str | None:
    """The ffmpeg ``-af`` chain for ``spec`` (None when it changes nothing).

    Pitch: resample-shift (``asetrate``) then restore the speed with ``atempo``;
    tempo multiplies into the same ``atempo``. Loudness is evened last so a
    pitched clip sits at the same level as an untouched one.
    """
    fx = parse_fx(spec)
    ratio = math.pow(2.0, fx.get("pitch", 0.0) / 12.0)
    tempo = fx.get("tempo", 1.0)
    if abs(ratio - 1.0) < 1e-6 and abs(tempo - 1.0) < 1e-6:
        return None
    parts: list[str] = []
    if abs(ratio - 1.0) >= 1e-6:
        parts += [f"asetrate={round(sample_rate * ratio)}", f"aresample={sample_rate}"]
    speed = tempo / ratio
    if abs(speed - 1.0) >= 1e-6:
        parts.append(f"atempo={speed:.5f}")
    parts.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    return ",".join(parts)


# ── the profile's lines, in every language ───────────────────────────────────
def kicker(lang: str | None, prof: Any = None) -> str:
    """The card's kicker for a character line (profile ``character.kicker``)."""
    if prof is None:
        from navig_obs.show import profile as profile_mod

        prof = profile_mod.active()
    return prof.lang_text("character.kicker", lang)


def deploy_line(layers: list[str], lang: str, headline: str = "", prof: Any = None) -> str | None:
    """What the character says when a patch lands, or None (nothing the audience sees).

    From the profile's ``deploy`` section: a language with a ``headline``
    template reads the patch's own headline; otherwise the ``layers`` template
    names the layers it touched (``layerNames``, at most ``maxLayers``, joined
    with that language's ``and``; the rest counted by ``more``)."""
    if prof is None:
        from navig_obs.show import profile as profile_mod

        prof = profile_mod.active()
    head = (prof.get("deploy.headline") or {}).get(lang)
    if headline and head:
        return head.replace("{headline}", headline.rstrip("."))
    table = prof.get("deploy.layerNames") or {}
    names = [table[k].get(lang) or table[k].get("en") or k for k in layers if k in table]
    template = prof.lang_text("deploy.layers", lang)
    if not names or not template:
        return None
    limit = int(prof.get("deploy.maxLayers") or 3)
    shown, more = names[:limit], len(names) - limit
    joiner = prof.lang_text("deploy.and", lang) or " and "
    listed = shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + joiner + shown[-1]
    tail = ""
    if more > 0:
        tail = (prof.lang_text("deploy.more", lang) or "").replace("{n}", str(more)).replace(
            "{s}", "s" if more > 1 else ""
        )
    return template.replace("{layers}", listed).replace("{more}", tail)
