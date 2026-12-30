"""navig-router — NAVIG's native LLM router.

One OpenAI- and Anthropic-compatible endpoint in front of every provider the
operator already has a key for. The package is deliberately thin: :mod:`config`
owns the registry, :mod:`convert` owns the wire shapes, :mod:`router` owns
retries/failover/accounting, and :mod:`deck_routes` only translates HTTP.
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
