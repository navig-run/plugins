"""Model capabilities — inferred from what the running account actually offers.

The app shows a label per model ("GPT-6.1 Sol", "Kimi K3 Thinking", "Claude Opus 5.5 Max").
There is no separate reasoning switch in this build: **reasoning is a property of the model**
(the "Thinking" variants), and the tier is a property of the account (a `menuitem` submenu =
gated). So capabilities are derived from the live labels and the menu's own structure, with an
optional operator override map — never from a hardcoded model list, which goes stale the day a
new model ships.

Overrides live in ``plugins.perplexity.model_traits`` and win over the heuristics::

    navig config set plugins.perplexity.model_traits.grok4 '{speed: 3, writing: 2}'
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

_THINKING = re.compile(r"\b(thinking|reasoning|r1)\b", re.I)
_STRONG = re.compile(r"\b(thinking|reasoning|sol|opus|max|pro|ultra)\b", re.I)
_FAST = re.compile(r"\b(flash|fast|mini|lite|haiku|turbo)\b", re.I)
_WRITER = re.compile(r"\b(claude|sonnet|gpt|gemini|grok|fable)\b", re.I)

#: Trait scale 0–3. Higher is better for that job; speed 3 is the fastest.
_TRAITS = ("speed", "writing", "reasoning", "research")


@dataclass(frozen=True)
class ModelCap:
    """One selectable model, as the running account exposes it."""

    label: str
    family: str
    gated: bool = False
    traits: dict[str, int] = field(default_factory=dict)
    notes: str = ""

    @property
    def thinking(self) -> bool:
        """Does this model do its own reasoning? (The build has no separate toggle.)"""
        return bool(_THINKING.search(self.label))

    @property
    def auto_router(self) -> bool:
        """The app's own "let us pick" entry — it cannot be verified, so routing never uses it."""
        return self.label.strip().lower() in ("best", "auto")

    def trait(self, name: str) -> int:
        return int(self.traits.get(name, 0))

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "family": self.family,
            "gated": self.gated,
            "thinking": self.thinking,
            "auto_router": self.auto_router,
            "traits": dict(self.traits),
            "notes": self.notes,
        }


def _family(label: str) -> str:
    return re.split(r"[\s\-_.]+", label.strip().lower())[0] if label.strip() else ""


def _score(label: str) -> dict[str, int]:
    """Heuristic traits from the label. Deliberately coarse — routing only needs an order."""
    speed = 1
    writing = 2
    reasoning = 1
    research = 1
    if _FAST.search(label):
        speed, reasoning = 3, 0
    if _THINKING.search(label):
        speed, reasoning, research = 1, 3, 3
    if _STRONG.search(label):
        reasoning = max(reasoning, 3)
        research = max(research, 2)
        speed = min(speed, 1)
    if _WRITER.search(label):
        writing = 3
    if re.search(r"\bbest\b", label, re.I):
        # "Best" is the app's own router: good at everything, best at nothing.
        return {"speed": 2, "writing": 2, "reasoning": 2, "research": 2}
    return {"speed": speed, "writing": writing, "reasoning": reasoning, "research": research}


def overrides() -> dict[str, dict[str, Any]]:
    """Operator trait overrides (``plugins.perplexity.model_traits``), best effort."""
    try:
        from navig_sdk import settings  # noqa: PLC0415 - the package also runs standalone
    except ImportError:
        return {}
    raw = settings.get("perplexity", "model_traits", {}) or {}
    return raw if isinstance(raw, dict) else {}


def describe(label: str, *, gated: bool = False) -> ModelCap:
    """One model, with config overrides applied."""
    base = _score(label)
    patch = {}
    for key, value in overrides().items():
        if str(key).lower() in label.lower().replace(" ", "") and isinstance(value, dict):
            patch = value
            break
    traits = {t: int(patch.get(t, base[t])) for t in _TRAITS}
    return ModelCap(
        label=label,
        family=_family(label),
        gated=gated,
        traits=traits,
        notes=str(patch.get("notes") or ""),
    )


def build(items: Iterable[dict[str, Any]]) -> list[ModelCap]:
    """Every model in the live menu, gated tiers included (flagged, never selectable)."""
    out: list[ModelCap] = []
    for item in items or []:
        label = str(item.get("label") or "").strip()
        if not label:
            continue
        out.append(describe(label, gated=bool(item.get("gated"))))
    return out


def _key(text: str) -> str:
    return re.sub(r"[\s\-_.,]+", "", str(text or "").lower())


def find(caps: list[ModelCap], wanted: str) -> ModelCap | None:
    """Resolve an operator-named model: exact, then prefix, then substring (case/punct-blind)."""
    want = _key(wanted)
    if not want:
        return None
    for match in (
        [c for c in caps if _key(c.label) == want],
        [c for c in caps if _key(c.label).startswith(want)],
        [c for c in caps if want in _key(c.label)],
    ):
        if match:
            return match[0]
    return None


def best(caps: list[ModelCap], trait: str, *, require_thinking: bool | None = None) -> ModelCap | None:
    """Highest-scoring selectable model for *trait*; ties keep the app's own order."""
    pool = [c for c in caps if not c.gated]
    if require_thinking is True:
        pool = [c for c in pool if c.thinking]
    elif require_thinking is False:
        pool = [c for c in pool if not c.thinking]
    if not pool:
        return None
    return max(pool, key=lambda c: (c.trait(trait), c.trait("reasoning"), c.trait("writing")))


def thinking_models(caps: list[ModelCap]) -> list[ModelCap]:
    return [c for c in caps if c.thinking and not c.gated]
