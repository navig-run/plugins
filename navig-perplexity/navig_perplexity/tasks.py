"""Task categories and the routing policy that turns a request into a model + reasoning mode.

The operator asks for *work* ("write a launch post", "compare three architectures"), not for a
model. This module is the one place that decides what that means:

* a **task** — what kind of intellectual work it is, which fixes the default reasoning need,
  the search mode and the traits the model must be good at;
* a **model** — chosen from the *live* menu by trait score, with the operator's explicit
  request always winning, and never silently downgraded (a gated or missing model is an error,
  not a substitution);
* a **reasoning mode** — this build has no separate switch, so "reasoning" means selecting a
  model that thinks (``Kimi K3 Thinking``) or one that does not (``Gemini 3.8 Flash``). The
  decision records *how* it was satisfied so the caller is never lied to.

The table is data, not code paths: adding a category is one entry, and the operator can
override any preference with ``plugins.perplexity.task_preferences``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from . import registry

#: Which modes this build actually exposes, and what the driver can verify.
SUPPORTED_MODES = ("search", "computer", "research")


class RoutingError(RuntimeError):
    """An explicit requirement cannot be honoured — never silently substituted."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


@dataclass(frozen=True)
class TaskSpec:
    name: str
    category: str
    summary: str
    #: Trait weights (registry._TRAITS). Higher weight = matters more for this work.
    traits: dict[str, int]
    #: Console order: model labels/substrings tried first, before trait scoring.
    prefer: tuple[str, ...] = ()
    #: What "auto" reasoning should decide: ``on``, ``off`` or ``auto`` (by prompt size).
    reasoning: str = "off"
    mode: str = "search"
    #: For critique / second opinions: a different family than the last used model.
    different_family: bool = False


TASKS: dict[str, TaskSpec] = {
    spec.name: spec
    for spec in (
        TaskSpec(
            "research",
            "research",
            "collect sources and report what they say",
            {"research": 3, "speed": 1, "writing": 1},
            prefer=("best",),
            reasoning="off",
        ),
        TaskSpec(
            "investigate",
            "technical",
            "work out why something happens and what to do about it",
            {"reasoning": 3, "research": 2, "speed": 1},
            reasoning="on",
        ),
        TaskSpec(
            "article",
            "writing",
            "a publication-ready article or blog post",
            {"writing": 3, "reasoning": 1, "research": 1},
            prefer=("claude", "sol", "best"),
            # Articles are the long-form case: turn the model's own reasoning on so the draft
            # is argued, structured and detailed rather than one fast pass.
            reasoning="on",
        ),
        TaskSpec(
            "marketing",
            "marketing",
            "launch copy, campaigns, positioning",
            {"writing": 3, "reasoning": 2},
            prefer=("claude", "sol", "best"),
            reasoning="off",
        ),
        TaskSpec(
            "social",
            "marketing",
            "posts and threads for a social channel",
            {"writing": 2, "speed": 3},
            prefer=("flash", "best"),
            reasoning="off",
        ),
        TaskSpec(
            "naming",
            "creative",
            "names, slogans, taglines, brand language",
            {"writing": 2, "reasoning": 2, "speed": 2},
            prefer=("claude", "sol"),
            reasoning="off",
        ),
        TaskSpec(
            "brainstorm",
            "creative",
            "options, angles and product/UX ideas",
            {"speed": 3, "reasoning": 2, "writing": 1},
            prefer=("flash", "best"),
            reasoning="off",
        ),
        TaskSpec(
            "analysis",
            "analysis",
            "market, competitor, architecture or business analysis",
            {"reasoning": 3, "research": 2},
            reasoning="on",
        ),
        TaskSpec(
            "compare",
            "analysis",
            "weigh options against criteria and recommend one",
            {"reasoning": 3, "writing": 1},
            reasoning="on",
        ),
        TaskSpec(
            "translate",
            "writing",
            "translate or localise text faithfully",
            {"writing": 3, "speed": 2},
            prefer=("claude", "best"),
            reasoning="off",
        ),
        TaskSpec(
            "critique",
            "review",
            "independent criticism and revision notes",
            {"reasoning": 3, "writing": 2},
            reasoning="on",
            different_family=True,
        ),
        TaskSpec(
            "second-opinion",
            "review",
            "a different capable model's independent view",
            {"reasoning": 3, "writing": 1},
            reasoning="on",
            different_family=True,
        ),
        TaskSpec(
            "report",
            "writing",
            "a long structured report from research",
            {"writing": 2, "reasoning": 2, "research": 2},
            reasoning="on",
        ),
        TaskSpec(
            "rewrite",
            "writing",
            "tighten, restyle or shorten existing text",
            {"speed": 3, "writing": 2},
            prefer=("flash", "best"),
            reasoning="off",
        ),
        TaskSpec(
            "structured",
            "data",
            "produce structured output (JSON, tables, lists) from a brief",
            {"speed": 2, "reasoning": 2},
            reasoning="off",
        ),
        TaskSpec(
            "general",
            "general",
            "anything that does not clearly fit another category",
            {"writing": 2, "reasoning": 1, "speed": 1},
            prefer=("best",),
            reasoning="auto",
        ),
    )
}

#: How an operator's word for the work maps onto a spec.
ALIASES: dict[str, str] = {
    "blog": "article",
    "post": "article",
    "essay": "article",
    "copy": "marketing",
    "ads": "marketing",
    "campaign": "marketing",
    "launch": "marketing",
    "brand": "naming",
    "branding": "naming",
    "slogan": "naming",
    "idea": "brainstorm",
    "ideas": "brainstorm",
    "ux": "brainstorm",
    "design": "brainstorm",
    "product": "brainstorm",
    "strategy": "analysis",
    "plan": "analysis",
    "planning": "analysis",
    "architecture": "compare",
    "review": "critique",
    "edit": "critique",
    "editorial": "critique",
    "localize": "translate",
    "localise": "translate",
    "shorten": "rewrite",
    "restyle": "rewrite",
    "opinion": "second-opinion",
    "opinion2": "second-opinion",
    "long-form": "report",
    "longform": "report",
    "json": "structured",
    "table": "structured",
}

#: Prompt shapes worth detecting when the caller says ``--task auto``.
_DETECT = (
    ("naming", r"\b(name|names|naming|slogan|tagline|brand|title options)\b"),
    ("marketing", r"\b(launch copy|ad copy|headline|landing page|positioning|pitch|campaign)\b"),
    ("social", r"\b(tweet|thread|linkedin|instagram|social post|reddit post)\b"),
    ("translate", r"\b(translate|translation|in french|in german|in russian|locali[sz]e)\b"),
    ("rewrite", r"\b(rewrite|shorten|tighten|restyle|reword|proofread)\b"),
    ("critique", r"\b(critique|review this|tear (it|this) apart|what is wrong with|second pair of eyes)\b"),
    ("compare", r"\b(compare|versus|vs\.?|trade-?offs?|which (one|option) is better)\b"),
    ("analysis", r"\b(analyse|analyze|analysis|market|competitor|strategy|business case|roadmap)\b"),
    ("investigate", r"\b(why (does|is|did)|root cause|debug|diagnose|investigate|explain why)\b"),
    ("article", r"\b(write (an?|the) article|blog post|essay|newsletter|op-?ed)\b"),
    ("report", r"\b(report|whitepaper|deep dive|long-form|briefing)\b"),
    ("research", r"\b(research|sources?|cite|find out|look up|latest)\b"),
)


def resolve_task(name: str | None, prompt: str = "") -> TaskSpec:
    """The spec for *name* (alias-aware), or the one a prompt most obviously describes."""
    key = (name or "auto").strip().lower()
    if key in ("", "auto"):
        return TASKS[_detect(prompt)]
    key = ALIASES.get(key, key)
    if key in TASKS:
        return TASKS[key]
    known = ", ".join(sorted(TASKS))
    raise RoutingError(f"unknown task {name!r}", f"known tasks: {known}")


def _detect(prompt: str) -> str:
    text = (prompt or "").lower()
    for task, pattern in _DETECT:
        if re.search(pattern, text):
            return task
    return "general"


def preferences() -> dict[str, dict[str, Any]]:
    """Operator overrides (``plugins.perplexity.task_preferences``), best effort."""
    try:
        from navig_sdk import settings  # noqa: PLC0415
    except ImportError:
        return {}
    raw = settings.get("perplexity", "task_preferences", {}) or {}
    return raw if isinstance(raw, dict) else {}


@dataclass
class Decision:
    """What will be sent, and why. Every field is a *decision*, later confirmed against the UI."""

    task: TaskSpec
    model: registry.ModelCap
    reasoning: str
    reasoning_via: str
    mode: str
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "task": self.task.name,
            "task_category": self.task.category,
            "model": self.model.label,
            "model_thinking": self.model.thinking,
            "reasoning": self.reasoning,
            "reasoning_via": self.reasoning_via,
            "mode": self.mode,
            "notes": list(self.notes),
        }


def _weighted(cap: registry.ModelCap, weights: dict[str, int]) -> float:
    total = sum(weights.values()) or 1
    return sum(cap.trait(trait) * weight for trait, weight in weights.items()) / total


def route(
    prompt: str,
    *,
    task: str | None = None,
    models: list[registry.ModelCap],
    model: str = "auto",
    reasoning: str = "auto",
    mode: str = "auto",
    previous_model: str | None = None,
) -> Decision:
    """Decide model, reasoning and mode for this request.

    Explicit requirements win or fail loudly; nothing is silently swapped for something weaker.
    """
    spec = resolve_task(task, prompt)
    patch = preferences().get(spec.name) or preferences().get(spec.category) or {}
    if isinstance(patch, dict) and patch.get("traits"):
        spec = TaskSpec(**{**spec.__dict__, "traits": {**spec.traits, **patch["traits"]}})
    if isinstance(patch, dict) and patch.get("prefer"):
        spec = TaskSpec(**{**spec.__dict__, "prefer": tuple(patch["prefer"])})
    if isinstance(patch, dict) and patch.get("reasoning"):
        spec = TaskSpec(**{**spec.__dict__, "reasoning": patch["reasoning"]})
    if isinstance(patch, dict) and patch.get("mode"):
        spec = TaskSpec(**{**spec.__dict__, "mode": patch["mode"]})

    selectable = [c for c in models if not c.gated and not c.auto_router]
    if not selectable:
        raise RoutingError("the app offers no selectable model", "navig perplexity models")

    notes: list[str] = []

    want_reasoning = (reasoning or "auto").strip().lower()
    if want_reasoning not in ("auto", "on", "off"):
        raise RoutingError(f"--reasoning must be auto, on or off (got {reasoning!r})")
    if want_reasoning == "auto":
        think = spec.reasoning if spec.reasoning != "auto" else ("on" if len(prompt) > 1200 else "off")
    else:
        think = want_reasoning

    requested_model = (model or "auto").strip()
    thinking_pool = [c for c in selectable if c.thinking]
    plain_pool = [c for c in selectable if not c.thinking]

    if requested_model.lower() != "auto":
        chosen = registry.find(models, requested_model)
        if chosen is None:
            raise RoutingError(
                f"no model matching {requested_model!r} in the running account",
                "see `navig perplexity models`",
            )
        if chosen.gated:
            raise RoutingError(
                f"{chosen.label!r} is a gated tier on this account",
                "pick a selectable model, or upgrade the plan in the app",
            )
        if think == "on" and not chosen.thinking:
            if reasoning.strip().lower() == "on":
                raise RoutingError(
                    f"{chosen.label!r} has no reasoning mode, and --reasoning on was explicit",
                    "pick a model labelled Thinking, or pass --reasoning off",
                )
            # Only the *task's* preference asked for thinking; an explicitly chosen plain model
            # wins over it, with a note so the caller knows the draft is a single pass.
            think = "off"
            notes.append(
                f"{chosen.label} has no Thinking switch; the task's thinking preference was dropped"
            )
        if think == "off" and chosen.thinking:
            notes.append(f"{chosen.label} reasons by design; --reasoning off cannot disable it")
    else:
        pool = thinking_pool if think == "on" else plain_pool
        if not pool:  # reasoning demand does not match what exists → say so
            if think == "on" and reasoning.lower() == "on":
                raise RoutingError(
                    "no thinking model is selectable on this account, and --reasoning on was explicit",
                    "pass --reasoning auto/off, or upgrade the plan",
                )
            pool = selectable
            notes.append("no model matched the reasoning preference; used the best available")
        chosen = None
        for needle in spec.prefer:
            hit = next((c for c in pool if needle.lower() in c.label.lower()), None)
            if hit is not None:
                chosen = hit
                break
        if chosen is None:
            chosen = max(pool, key=lambda c: (_weighted(c, spec.traits), -len(c.label)))
        if spec.different_family and previous_model:
            same = registry.find(models, previous_model)
            if same is not None and chosen.family == same.family:
                alt = next((c for c in pool if c.family != same.family), None)
                if alt is not None:
                    notes.append(
                        f"chose {alt.label} over {chosen.label} so the second opinion is not the same family"
                    )
                    chosen = alt

    want_mode = (mode or "auto").strip().lower()
    chosen_mode = spec.mode if want_mode == "auto" else want_mode
    if chosen_mode not in SUPPORTED_MODES:
        raise RoutingError(
            f"mode {chosen_mode!r} is not supported by this build",
            f"supported: {', '.join(SUPPORTED_MODES)} (Computer is a separate agent mode; "
            "Model Council and Learn Step by Step are not exposed here)",
        )
    if chosen_mode == "computer":
        notes.append("Computer mode has no model picker; the model is chosen by the app there")

    return Decision(
        task=spec,
        model=chosen,
        reasoning=think,
        reasoning_via="model" if chosen.thinking != (think == "off") else "model",
        mode=chosen_mode,
        notes=notes,
    )
