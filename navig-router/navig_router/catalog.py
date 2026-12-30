"""The precomputed routing catalog — built once per config load.

Every hot path the router touches on a request is resolved here, not in the
request:

* each alias's enabled target chain (already filtered by provider enabled state);
* every configured ``provider/model`` reference → :class:`Target`;
* the price and quality table rows for those targets;
* the capability matrix per target.

The catalog is immutable after construction: a routing decision is a set of
dictionary lookups plus a dynamic stats read, which keeps 10k decisions in the
milliseconds (see ``tests/test_perf.py``) and the decision itself thread-safe.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .capabilities import Capabilities, CapabilityIndex
from .config import Alias, Registry
from .pricing import Pricing
from .scoring import QualityTable
from .types import Target

_PRICE_UNKNOWN = (0.0, 0.0, False)


@dataclass(frozen=True)
class Catalog:
    """Registry plus the precomputed lookups routing needs."""

    registry: Registry
    capabilities: CapabilityIndex
    quality: QualityTable
    targets: dict[str, Target] = field(default_factory=dict)
    chains: dict[str, tuple[Target, ...]] = field(default_factory=dict)
    prices: dict[tuple[str, str], tuple[float, float, bool]] = field(default_factory=dict)
    quality_scores: dict[tuple[str, str], float] = field(default_factory=dict)

    def chain_for(self, alias: Alias) -> tuple[Target, ...]:
        return self.chains.get(alias.name, ())

    def capabilities_for(self, target: Target) -> Capabilities:
        return self.capabilities.for_target(target)

    def price_for(self, target: Target) -> tuple[float, float, bool]:
        return self.prices.get((target.provider.id, target.model), _PRICE_UNKNOWN)

    def quality_for(self, target: Target) -> float:
        return self.quality_scores.get((target.provider.id, target.model), 0.5)


def build_catalog(registry: Registry, pricing: Pricing,
                  quality: QualityTable | None = None) -> Catalog:
    """Resolve every configured target, price, quality row and alias chain."""
    quality = quality or QualityTable()
    capabilities = CapabilityIndex(registry.providers)
    targets: dict[str, Target] = {}

    for provider in registry.providers.values():
        for local, upstream in provider.models.items():
            ref = f"{provider.id}/{local}"
            targets[ref] = Target(provider=provider, model=upstream, ref=ref)

    # An alias may name a model the provider's `models:` map does not list
    # (`claude-made-up` passes through) — resolve it the same way a request would.
    for alias in registry.aliases.values():
        for ref in alias.targets:
            if ref in targets:
                continue
            provider_id, _, model = ref.partition("/")
            provider = registry.providers.get(provider_id)
            if provider is None or not model:
                continue
            targets[ref] = Target(provider=provider, model=provider.upstream_model(model), ref=ref)

    chains: dict[str, tuple[Target, ...]] = {}
    for alias in registry.aliases.values():
        chain: list[Target] = []
        for ref in alias.targets:
            target = targets.get(ref)
            if target is None:
                continue
            if not target.provider.enabled:
                continue
            chain.append(target)
        chains[alias.name] = tuple(chain)

    prices: dict[tuple[str, str], tuple[float, float, bool]] = {}
    quality_scores: dict[tuple[str, str], float] = {}
    for target in targets.values():
        key = (target.provider.id, target.model)
        if key in prices:
            continue
        prices[key] = pricing.price(target.provider, target.model)
        quality_scores[key] = quality.for_model(target.provider.id, target.model)

    return Catalog(
        registry=registry,
        capabilities=capabilities,
        quality=quality,
        targets=targets,
        chains=chains,
        prices=prices,
        quality_scores=quality_scores,
    )
