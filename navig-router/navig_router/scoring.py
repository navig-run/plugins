"""Weighted multi-factor scoring — the ``score`` routing strategy.

Each eligible candidate gets five components in ``[0, 1]``:

``quality``      a small model-quality table, config-overridable;
``cost``         the estimated request cost, normalised across the candidates
                 (the cheapest scores 1, the dearest 0);
``latency``      the recorded mean latency, or a per-model prior when the model
                 has never answered;
``reliability``  the recorded success rate, smoothed toward a prior;
``context``      how much headroom the model's context window leaves.

``score = Σ component × weight`` with weights resolved from the global config
plus an optional per-alias override. Ties break on lower estimated cost, then
on the alias's declared order — so a decision is always reproducible.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .stats import StatsStore
from .types import Target

COMPONENTS = ("quality", "cost", "latency", "reliability", "context")

#: Sensible defaults: quality first, then price, then speed.
DEFAULT_WEIGHTS: dict[str, float] = {
    "quality": 0.35,
    "cost": 0.30,
    "latency": 0.15,
    "reliability": 0.10,
    "context": 0.10,
}

DEFAULT_QUALITY = 0.5
PRIOR_SUCCESS_RATE = 0.98
PRIOR_WEIGHT = 4.0
DEFAULT_PRIOR_LATENCY_MS = 1500.0

#: Model-name patterns → quality, most specific first. A prefix such as
#: ``claude-opus`` matches ``openrouter/anthropic/claude-opus-4.8`` too.
QUALITY_PATTERNS: tuple[tuple[str, float], ...] = (
    ("claude-opus", 1.00),
    ("claude-sonnet", 0.90),
    ("claude-haiku", 0.65),
    ("gpt-5", 0.95),
    ("gpt-4.1-nano", 0.45),
    ("gpt-4.1-mini", 0.60),
    ("gpt-4.1", 0.85),
    ("o4-mini", 0.75),
    ("o3", 0.90),
    ("o1", 0.85),
    ("gemini-2.5-pro", 0.90),
    ("gemini-2.5-flash", 0.70),
    ("gemini", 0.70),
    ("deepseek-reasoner", 0.75),
    ("deepseek-chat", 0.60),
    ("mimo-v2.6-pro-ultraspeed", 0.80),
    ("mimo-v2.6-pro", 0.70),
    ("mimo", 0.60),
    ("llama3.2", 0.40),
    ("qwen2.5", 0.45),
)

#: Model-name patterns → mean latency prior in milliseconds.
LATENCY_PRIORS: tuple[tuple[str, float], ...] = (
    ("haiku", 650.0),
    ("flash", 700.0),
    ("nano", 650.0),
    ("mini", 800.0),
    ("mimo", 900.0),
    ("chat", 1100.0),
    ("sonnet", 1400.0),
    ("gpt-5", 2000.0),
    ("opus", 2400.0),
    ("reasoner", 3000.0),
    ("llama3.2", 500.0),
    ("qwen2.5", 600.0),
)


@dataclass(frozen=True)
class ScoreBreakdown:
    """One candidate's components, weighted contributions and final score."""

    target: Target
    score: float
    components: dict[str, float]
    weighted: dict[str, float]
    quality: float
    cost_usd: float
    price_known: bool
    latency_ms: float
    latency_source: str
    reliability: float
    context_window: int
    context_fit: float
    tokens: int

    @property
    def label(self) -> str:
        return self.target.label

    def public(self) -> dict[str, Any]:
        return {
            "model": self.label,
            "ref": self.target.ref,
            "score": round(self.score, 6),
            "components": {key: round(value, 6) for key, value in self.components.items()},
            "weighted": {key: round(value, 6) for key, value in self.weighted.items()},
            "cost_usd": round(self.cost_usd, 8),
            "price_known": self.price_known,
            "latency_ms": round(self.latency_ms, 1),
            "latency_source": self.latency_source,
            "reliability": round(self.reliability, 6),
            "context_window": self.context_window,
            "context_fit": round(self.context_fit, 6),
            "tokens": self.tokens,
        }


class QualityTable:
    """The built-in quality table, plus ``router.scoring.quality`` overrides."""

    def __init__(self, overrides: dict[str, float] | None = None) -> None:
        self._overrides = {
            str(key).strip().lower(): _clamp(float(value))
            for key, value in (overrides or {}).items()
            if str(key).strip()
        }

    def for_model(self, provider_id: str, model: str) -> float:
        name = str(model or "").strip().lower()
        bare = name.split("/", 1)[1] if "/" in name else name
        ref = f"{provider_id}/{name}".lower()
        for key, value in self._overrides.items():
            if key in ("*", ref, name, bare):
                return value
        best: tuple[int, float] | None = None
        for key, value in self._overrides.items():
            if key != "*" and bare.startswith(key) and (best is None or len(key) > best[0]):
                best = (len(key), value)
        if best is not None:
            return best[1]
        for pattern, value in QUALITY_PATTERNS:
            if pattern in bare:
                return value
        return DEFAULT_QUALITY


def resolve_weights(settings_weights: dict[str, float] | None,
                    alias_weights: dict[str, float] | None = None) -> dict[str, float]:
    """Merge global + per-alias weights and normalise them to sum to 1."""
    merged = {component: float(DEFAULT_WEIGHTS[component]) for component in COMPONENTS}
    for source in (settings_weights or {}, alias_weights or {}):
        for key, value in source.items():
            if key in merged:
                merged[key] = max(0.0, float(value))
    total = sum(merged.values())
    if total <= 0:
        return dict(DEFAULT_WEIGHTS)
    return {key: value / total for key, value in merged.items()}


def prior_latency_ms(model: str) -> float:
    name = str(model or "").strip().lower()
    for pattern, value in LATENCY_PRIORS:
        if pattern in name:
            return value
    return DEFAULT_PRIOR_LATENCY_MS


def reliability_from(metrics: dict[str, Any]) -> float:
    """A smoothed success rate — never 0 and never 1 from a handful of calls."""
    requests = max(0, int(metrics.get("requests") or 0))
    errors = max(0, min(requests, int(metrics.get("errors") or 0)))
    successes = requests - errors
    return (successes + PRIOR_SUCCESS_RATE * PRIOR_WEIGHT) / (requests + PRIOR_WEIGHT)


def context_fit(tokens: int, window: int) -> float:
    """1.0 while at most half the window is used, 0.0 at the window's edge."""
    if window <= 0 or tokens <= 0:
        return 1.0
    ratio = tokens / window
    if ratio >= 1.0:
        return 0.0
    if ratio <= 0.5:
        return 1.0
    return 1.0 - (ratio - 0.5) / 0.5


@dataclass(frozen=True)
class CandidateInput:
    """Everything the scorer needs about one already-eligible target."""

    target: Target
    quality: float
    cost_usd: float
    price_known: bool
    latency_ms: float
    latency_source: str
    reliability: float
    context_window: int


def latency_score(latency_ms: float) -> float:
    """A bounded speed score: 500 ms ≈ 0.67, 1.5 s = 0.40, 4 s ≈ 0.20."""
    return 1.0 / (1.0 + max(0.0, latency_ms) / 1000.0)


def evaluate(inputs: list[CandidateInput], *, prompt_tokens: int,
             expected_completion_tokens: int,
             weights: dict[str, float]) -> list[ScoreBreakdown]:
    """Score every candidate, normalising cost across the priced ones."""
    priced = [item.cost_usd for item in inputs if item.price_known]
    low = min(priced) if priced else 0.0
    high = max(priced) if priced else 0.0
    tokens = max(0, prompt_tokens) + max(0, expected_completion_tokens)

    breakdowns: list[ScoreBreakdown] = []
    for item in inputs:
        if not item.price_known:
            cost_component = 0.5
        elif high - low <= 1e-15:
            cost_component = 1.0
        else:
            cost_component = 1.0 - (item.cost_usd - low) / (high - low)
        components = {
            "quality": _clamp(item.quality),
            "cost": _clamp(cost_component),
            "latency": _clamp(latency_score(item.latency_ms)),
            "reliability": _clamp(item.reliability),
            "context": _clamp(context_fit(tokens, item.context_window)),
        }
        weighted = {key: components[key] * weights[key] for key in COMPONENTS}
        breakdowns.append(ScoreBreakdown(
            target=item.target,
            score=sum(weighted.values()),
            components=components,
            weighted=weighted,
            quality=components["quality"],
            cost_usd=item.cost_usd,
            price_known=item.price_known,
            latency_ms=item.latency_ms,
            latency_source=item.latency_source,
            reliability=components["reliability"],
            context_window=item.context_window,
            context_fit=components["context"],
            tokens=tokens,
        ))
    return breakdowns


def rank(breakdowns: list[ScoreBreakdown]) -> list[ScoreBreakdown]:
    """Highest score first; ties fall back to cost, then declared order."""
    index = {id(item): position for position, item in enumerate(breakdowns)}
    return sorted(
        breakdowns,
        key=lambda item: (-item.score, item.cost_usd, index[id(item)]),
    )


def metrics_for(stats: StatsStore, target: Target) -> dict[str, Any]:
    """Read one model's recorded counters (no write, no network)."""
    return stats.model_metrics(target.provider.id, target.model)


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))
