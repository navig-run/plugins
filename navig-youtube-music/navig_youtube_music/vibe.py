"""The vibe engine: explainable mood/occasion → music recipe selection.

It never claims to *detect* a mood. It collects **signals** the operator consented to and
returns the evidence with every choice:

* what the operator said (explicit words; the agent passes them verbatim — no microphone);
* local time/date → late night, morning, weekend, seasons, holidays (Christmas etc.);
* recent listening behaviour from NAVIG's opt-in event log → skip ratio / restlessness;
* an optional "working" flag the agent sets when the operator says they are working;
* a small local feedback store (starts/likes/skips per recipe and seed) — inspectable and
  erasable with ``vibe --forget``.

Nothing here talks to the network, reads the screen, the microphone or the camera. Every
selection is a *recipe* (a curated seed list + energy + notes) turned into playback by the
service (play a seed, then start a YouTube Music mix), and the result reports exactly which
signal won.

The safety rule that matters: "I am sad" selects **comfort**, not sad songs and not a forced
smile; "make me happier"/"cheer me up" selects **cheer_up**. Neither is therapy and the skill
says so.
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from . import state as statemod

# ── recipe catalogue ─────────────────────────────────────────────────────────

_RECIPES_PATH = Path(__file__).with_name("recipes.json")


def load_catalogue() -> dict[str, Any]:
    """Load the curated recipe catalogue shipped with the plugin."""
    try:
        data = json.loads(_RECIPES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # pragma: no cover - packaging failure
        raise RuntimeError(f"the vibe recipe catalogue is unreadable: {exc}") from exc
    return data


CATALOGUE = load_catalogue()
RECIPES: dict[str, dict[str, Any]] = CATALOGUE["recipes"]
OCCASION_BIAS: dict[str, str] = CATALOGUE["occasion_bias"]


# ── text → intent ────────────────────────────────────────────────────────────

#: Word starts, folded to lowercase and accent-stripped. Order matters: the first intent
#: with a match wins, except the comfort/cheer special case handled below.
INTENT_LEXICON: dict[str, tuple[str, ...]] = {
    "cheer_up": (
        "cheer me up", "cheer up", "make me happier", "make me happy", "happier", "feel better",
        "uplift", "good mood", "подними настроение", "подними настроение", "веселее",
        "сделаи веселее", "сделай веселее", "хочу веселья",
        "remonte le moral", "rends moi heureux", "me rendre heureux", "gaie",
    ),
    "festive": (
        "christmas", "xmas", "holiday music", "new year", "festive", "рождеств", "новый год",
        "новогодн", "noël", "noel", "fêtes",
    ),
    "comfort": (
        "i am sad", "i'm sad", "im sad", "sad", "depressed", "down", "lonely", "rough day",
        "bad day", "tired", "exhausted", "burnt out", "burned out", "груст", "плохо", "устал",
        "тяжело", "одинок", "triste", "fatigué", "fatigue", "déprimé", "deprime",
    ),
    "focus_creative": (
        "cyberpunk", "darksynth", "synthwave", "retrowave", "coding music", "code to",
        "creative work", "design work", "киберпанк", "synthwave", "для кода",
    ),
    "focus_deep": (
        "focus", "deep work", "work music", "working", "study", "studying", "concentrate",
        "concentration", "no lyrics", "концентрац", "работать", "работа", "учёб", "учеба",
        "сосредоточ", "travailler", "concentration", "étudier",
    ),
    "energy_boost": (
        "energy", "workout", "gym", "run", "running", "pump", "banger", "энерг", "тренировк",
        "бег", "sport", "s'entraîner", "énergie",
    ),
    "wind_down": (
        "sleep", "sleepy", "bed", "wind down", "calm", "relax", "chill out", "late night",
        "спать", "сон", "ночь", "успоко", "расслаб", "dormir", "calme", "relaxant",
    ),
    "romantic": (
        "romantic", "love", "date night", "date", "romance", "романт", "любов", "свидан",
        "romantique", "amour",
    ),
    "nostalgia": (
        "nostalgia", "nostalgic", "oldies", "retro", "memory", "memories", "ностальг", "ретро",
        "nostalgie", "souvenirs",
    ),
    "discovery": (
        "new music", "discover", "surprise me", "something new", "новую музыку", "что-то новое",
        "découvrir", "nouveautés",
    ),
}

#: Phrases that flip a "sad" statement into "help me feel better".
_UPLIFT_MARKERS = (
    "happier", "happy", "cheer", "feel better", "uplift", "vecelee", "веселее",
    "heureux", "joie", "поднять настроение", "подними настроение",
)


def normalize_text(text: str) -> str:
    """Lowercase, fold ё/accents and collapse whitespace (matches the skill's folding)."""
    folded = unicodedata.normalize("NFKD", str(text or ""))
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    folded = folded.replace("ё", "е").replace("Ё", "Е").lower()
    folded = folded.replace("\u2019", "'").replace("\u2018", "'")
    return re.sub(r"\s+", " ", folded).strip()


def classify_intent(text: str, *, working: bool = False) -> dict[str, Any]:
    """Map the operator's words (and the working flag) to one intent, with evidence."""
    normalized = normalize_text(text)
    matched: dict[str, list[str]] = {}
    for intent, keywords in INTENT_LEXICON.items():
        hits = [keyword for keyword in keywords if keyword in normalized]
        if hits:
            matched[intent] = hits
    evidence: list[str] = []
    if working:
        evidence.append("the operator is working (agent/flag signal)")
    if "comfort" in matched and any(marker in normalized for marker in _UPLIFT_MARKERS):
        evidence.append("sad words plus an explicit uplift request → cheer_up")
        return {
            "intent": "cheer_up",
            "confidence": 0.92,
            "evidence": evidence + [f"matched: {', '.join(matched.get('cheer_up', [])) or 'uplift request'}"],
            "matched": matched,
            "source": "explicit-text",
        }
    priority = [name for name in INTENT_LEXICON if name != "festive"]
    for intent in priority:
        if intent in matched:
            confidence = 0.9 if intent in {"cheer_up", "comfort", "festive"} else 0.8
            return {
                "intent": intent,
                "confidence": confidence,
                "evidence": evidence + [f"matched: {', '.join(matched[intent][:4])}"],
                "matched": matched,
                "source": "explicit-text",
            }
    if "festive" in matched:
        return {
            "intent": "festive",
            "confidence": 0.8,
            "evidence": evidence + [f"matched: {', '.join(matched['festive'][:4])}"],
            "matched": matched,
            "source": "explicit-text",
        }
    if working:
        return {
            "intent": "focus_deep",
            "confidence": 0.6,
            "evidence": evidence,
            "matched": matched,
            "source": "working-flag",
        }
    return {
        "intent": "",
        "confidence": 0.0,
        "evidence": ["no explicit mood/focus words"],
        "matched": matched,
        "source": "none",
    }


# ── local context → occasion ─────────────────────────────────────────────────


def detect_occasion(now: datetime | None = None) -> dict[str, Any]:
    """Local clock/date → period, weekend, season and (fixed-date) holidays."""
    moment = now or datetime.now()
    hour = moment.hour
    if 0 <= hour < 5:
        period = "late_night"
    elif 5 <= hour < 12:
        period = "morning"
    elif 12 <= hour < 17:
        period = "afternoon"
    elif 17 <= hour < 22:
        period = "evening"
    else:
        period = "night"
    weekday = moment.weekday()  # Monday=0
    weekend = weekday >= 5
    month = moment.month
    season = (
        "winter" if month in (12, 1, 2)
        else "spring" if month in (3, 4, 5)
        else "summer" if month in (6, 7, 8)
        else "autumn"
    )
    holiday = ""
    day = moment.day
    if month == 12 and 15 <= day <= 26:
        holiday = "holiday_christmas"
    elif (month == 12 and day in (27, 28, 29, 30)) or (month == 12 and day == 31) or (
        month == 1 and day <= 2
    ):
        holiday = "holiday_new_year"
    elif month == 10 and day == 31:
        holiday = "holiday_halloween"
    elif month == 2 and day == 14:
        holiday = "holiday_valentine"
    evidence = [
        f"local time {moment.strftime('%Y-%m-%d %H:%M')} → {period}",
        f"season: {season}",
        f"weekend: {'yes' if weekend else 'no'}",
    ]
    if holiday:
        evidence.append(f"holiday: {holiday}")
    bias_keys = [holiday, period, "weekend" if weekend else "", f"season_{season}"]
    bias = next((OCCASION_BIAS[key] for key in bias_keys if key and key in OCCASION_BIAS), "discovery")
    return {
        "period": period,
        "weekend": weekend,
        "season": season,
        "holiday": holiday,
        "suggested_intent": bias,
        "evidence": evidence,
        "provenance": "local-clock",
    }


# ── listening behaviour → signals ───────────────────────────────────────────


def detect_behaviour(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Recent skip ratio from NAVIG's observed event log (never a mood claim)."""
    transitions: list[dict[str, Any]] = []
    for event in events:
        if str(event.get("type")) in {"track_changed", "playback_started"}:
            transitions.append(event)
    dwells: list[float] = []
    parsed: list[tuple[datetime, dict[str, Any]]] = []
    for event in transitions:
        stamp = str(event.get("timestamp") or "")
        try:
            parsed.append((datetime.fromisoformat(stamp.replace("Z", "+00:00")), event))
        except ValueError:
            continue
    for (first_at, first), (second_at, _second) in zip(parsed, parsed[1:]):
        if second_at <= first_at:
            continue
        dwells.append((second_at - first_at).total_seconds())
    recent = dwells[-20:]
    skips = [value for value in recent if value < 25.0]
    ratio = (len(skips) / len(recent)) if recent else None
    restless = ratio is not None and ratio >= 0.5
    settled = ratio is not None and ratio < 0.15
    evidence: list[str] = []
    if ratio is None:
        evidence.append("no recent listening history (event capture is opt-in)")
    else:
        evidence.append(
            f"{len(skips)} of the last {len(recent)} tracks were skipped in under 25 s "
            f"({ratio:.0%})"
        )
    return {
        "transitions": len(recent),
        "skip_ratio": round(ratio, 2) if ratio is not None else None,
        "restless": restless,
        "settled": settled,
        "evidence": evidence,
        "provenance": "navig-observed-events",
    }


# ── feedback store (local, inspectable, erasable) ────────────────────────────

_STORE_VERSION = 1


def _empty_store() -> dict[str, Any]:
    return {"version": _STORE_VERSION, "recipes": {}, "seeds": {}, "history": [], "session": {}}


class FeedbackStore:
    """Per-recipe/per-seed starts/likes/skips plus the last session — a local JSON file."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else statemod.vibe_path()

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _empty_store()
        if not isinstance(data, dict) or data.get("version") != _STORE_VERSION:
            return _empty_store()
        for key, value in _empty_store().items():
            data.setdefault(key, value)
        return data

    def save(self, data: dict[str, Any]) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(text, encoding="utf-8")
        import os

        os.replace(temp, self.path)
        return self.path

    # mutations ---------------------------------------------------------------
    def record_start(self, *, intent: str, recipe: str, seed: str, at: str) -> dict[str, Any]:
        data = self.load()
        bucket = data["recipes"].setdefault(recipe, {"starts": 0, "likes": 0, "skips": 0})
        bucket["starts"] = int(bucket.get("starts", 0)) + 1
        seed_bucket = data["seeds"].setdefault(seed, {"plays": 0, "likes": 0, "skips": 0})
        seed_bucket["plays"] = int(seed_bucket.get("plays", 0)) + 1
        data["history"].append(
            {"at": at, "intent": intent, "recipe": recipe, "seed": seed, "feedback": ""}
        )
        data["history"] = data["history"][-100:]
        self.save(data)
        return data

    def record_feedback(self, kind: str, *, at: str) -> dict[str, Any]:
        if kind not in {"like", "skip"}:
            raise ValueError("feedback must be like or skip")
        data = self.load()
        last = next(
            (row for row in reversed(data["history"]) if not row.get("feedback")), None
        )
        if last is None:
            raise LookupError("no recent vibe start to attach feedback to")
        last["feedback"] = kind
        for collection, key in (("recipes", last.get("recipe")), ("seeds", last.get("seed"))):
            if not key:
                continue
            bucket = data[collection].setdefault(key, {})
            counter = "likes" if kind == "like" else "skips"
            bucket[counter] = int(bucket.get(counter, 0)) + 1
        self.save(data)
        return data

    def forget(self) -> dict[str, Any]:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        return {"forgotten": True, "path": str(self.path)}

    # session -----------------------------------------------------------------
    def start_session(self, *, intent: str, recipe: str, seed: str, at: str,
                      duration_s: int) -> dict[str, Any]:
        data = self.load()
        data["session"] = {
            "intent": intent,
            "recipe": recipe,
            "seed": seed,
            "started_at": at,
            "duration_s": int(duration_s),
        }
        self.save(data)
        return data["session"]

    def session(self) -> dict[str, Any]:
        return dict(self.load().get("session") or {})

    def end_session(self) -> dict[str, Any]:
        data = self.load()
        session = dict(data.get("session") or {})
        data["session"] = {}
        self.save(data)
        return session

    def summary(self) -> dict[str, Any]:
        data = self.load()
        return {
            "recipes": data.get("recipes") or {},
            "seeds": data.get("seeds") or {},
            "history": (data.get("history") or [])[-10:],
            "session": data.get("session") or {},
            "path": str(self.path),
        }


# ── selection ───────────────────────────────────────────────────────────────


def _behaviour_adjusted_intent(signals: dict[str, Any]) -> tuple[str, str]:
    intent = signals["intent"]["intent"]
    behaviour = signals["behaviour"]
    if not intent:
        return intent, ""
    if behaviour.get("restless") and intent in {"comfort", "wind_down"}:
        return "cheer_up", (
            f"switched from {intent} to cheer_up: {behaviour['evidence'][0] if behaviour['evidence'] else ''}"
        )
    return intent, ""


def select(
    signals: dict[str, Any],
    *,
    recipes: dict[str, dict[str, Any]] | None = None,
    store: dict[str, Any] | None = None,
    intent_override: str = "",
    seed_override: str = "",
) -> dict[str, Any]:
    """Pick intent → recipe → seed, with feedback weights, recent-avoidance and reasons."""
    recipes = recipes or RECIPES
    data = store or _empty_store()
    explicit = normalize_text(intent_override)
    if explicit and explicit in recipes:
        intent = explicit
        confidence = 1.0
        reason = f"forced recipe: {explicit}"
    else:
        adjusted, note = _behaviour_adjusted_intent(signals)
        intent = adjusted or signals["occasion"].get("suggested_intent") or "discovery"
        confidence = signals["intent"]["confidence"] or 0.5
        source = signals["intent"].get("source") or "none"
        if note:
            reason = note
        elif source == "explicit-text":
            # Keep the reason distinct from the intent evidence lines; the evidence already
            # names the matched words, so repeating them here made `--explain` print twice.
            reason = f"your words selected {intent}"
        elif source == "working-flag":
            reason = "the working flag selected focus_deep"
        else:
            reason = f"no mood words; local occasion suggested {intent}"
    if intent not in recipes:
        intent = "discovery"
        reason = "no recipe for that intent; falling back to discovery"
    recipe = recipes[intent]
    stats = (data.get("recipes") or {}).get(intent, {})
    score = (
        1.0
        + 0.5 * float(stats.get("likes", 0))
        - 0.7 * float(stats.get("skips", 0))
        + 0.2 * float(stats.get("starts", 0))
    )
    recent_seeds = [
        row.get("seed", "")
        for row in (data.get("history") or [])[-5:]
        if row.get("seed")
    ]
    candidates = list(recipe.get("seeds") or [])
    if seed_override.strip():
        candidates = [seed_override.strip()]
    if not candidates:
        candidates = ["Daft Punk radio"]
    seed_stats = data.get("seeds") or {}
    ranked: list[tuple[float, str]] = []
    for seed in candidates:
        bucket = seed_stats.get(seed, {})
        value = (
            1.0
            + 0.5 * float(bucket.get("likes", 0))
            - 0.7 * float(bucket.get("skips", 0))
            + 0.1 * float(bucket.get("plays", 0))
        )
        if seed in recent_seeds and len(candidates) > 1:
            value -= 1.0
        ranked.append((value, seed))
    ranked.sort(reverse=True)
    seed_score, seed = ranked[0]
    return {
        "intent": intent,
        "intent_confidence": confidence,
        "recipe": {
            "id": intent,
            "label": recipe.get("label", intent),
            "energy": recipe.get("energy", ""),
            "description": recipe.get("description", ""),
            "note": recipe.get("note", ""),
            "library_playlists": recipe.get("library_playlists") or [],
        },
        "seed": seed,
        "seed_candidates": len(candidates),
        "feedback_score": round(score, 2),
        "seed_score": round(seed_score, 2),
        "recent": seed in recent_seeds,
        "reason": reason,
        "seed_ranked": [{"seed": name, "score": round(value, 2)} for value, name in ranked[:5]],
    }


# ── one document that explains everything ───────────────────────────────────


def compute_signals(
    text: str,
    events: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    working: bool = False,
) -> dict[str, Any]:
    intent = classify_intent(text, working=working)
    occasion = detect_occasion(now)
    behaviour = detect_behaviour(events)
    return {
        "text": text,
        "intent": intent,
        "occasion": occasion,
        "behaviour": behaviour,
        "provenance": "explicit words + local clock + NAVIG-observed events",
    }


def explain_document(
    signals: dict[str, Any], selection: dict[str, Any], *, dry_run: bool = False
) -> dict[str, Any]:
    lines = [
        *signals["intent"]["evidence"],
        *signals["occasion"]["evidence"],
        *signals["behaviour"]["evidence"],
        selection["reason"],
        f"seed chosen: {selection['seed']} (seed score {selection.get('seed_score', 1.0):g})",
    ]
    why: list[str] = []
    for line in lines:
        if line and line not in why:
            why.append(line)
    return {
        "signals": signals,
        "selection": selection,
        "why": why,
        "dry_run": dry_run,
        "safety": (
            "mood/occasion are inferred from consented local signals only; no microphone, "
            "camera, biometrics or private files are used"
        ),
    }


def parse_duration(text: str) -> int:
    """``90m``/``1h30m``/``3600`` → seconds (max 12 h)."""
    raw = str(text or "").strip().lower()
    if not raw:
        return 0
    if raw.isdigit():
        return min(int(raw) * 60, 12 * 3600)
    matches = re.findall(r"(\d+)\s*([hm])", raw)
    if not matches:
        raise ValueError(f"cannot parse duration {text!r}")
    seconds = 0
    for value, unit in matches:
        seconds += int(value) * (3600 if unit == "h" else 60)
    return min(seconds, 12 * 3600)
