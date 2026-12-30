"""Cost accounting — per-million prices, and honest estimates when none exist.

The price table is NAVIG's audited ``navig.agent.usage_tracker.PRICE_TABLE`` when
core is importable (the same one ``navig cost`` uses), overlaid by the provider's
own ``pricing:`` block and a small local table for the endpoints core does not
price yet (DeepSeek, MiMo, local Ollama).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .config import Provider

logger = logging.getLogger(__name__)

#: USD per million tokens: ``provider -> {model: (input, output)}``.
LOCAL_PRICES: dict[str, dict[str, tuple[float, float]]] = {
    "deepseek": {
        "deepseek-chat": (0.27, 1.10),
        "deepseek-reasoner": (0.55, 2.19),
    },
    "mimo": {
        "mimo-v2.6-flash": (0.14, 0.28),
        "mimo-v2.6-pro": (0.435, 0.87),
        "mimo-v2.6-pro-ultraspeed": (4.35, 8.70),
    },
    "ollama": {"*": (0.0, 0.0)},
}

_LOCAL_FREE_HOSTS = ("127.0.0.1", "localhost", "::1")


class Pricing:
    """Resolve a per-million ``(input, output)`` pair for one provider/model."""

    def __init__(self) -> None:
        self._core: tuple[dict[str, tuple[float, float, float, float]], Any] | None = None
        self._core_loaded = False

    def price(self, provider: Provider, model: str) -> tuple[float, float, bool]:
        """``(input_per_m, output_per_m, known)``."""
        hit = _match(provider.pricing, model)
        if hit is not None:
            return hit[0], hit[1], True

        hit = _match(LOCAL_PRICES.get(provider.id, {}), model)
        if hit is not None:
            return hit[0], hit[1], True

        if any(host in provider.base_url for host in _LOCAL_FREE_HOSTS):
            return 0.0, 0.0, True

        for candidate in _candidates(model):
            core = self._core_table()
            if core is None:
                continue
            table, key_fn = core
            key = key_fn(candidate, table)
            if key is not None:
                pair = table[key]
                return float(pair[0]), float(pair[1]), True
        return 0.0, 0.0, False

    def cost(self, provider: Provider, model: str, prompt_tokens: int,
             completion_tokens: int) -> tuple[float, bool]:
        input_price, output_price, known = self.price(provider, model)
        cost = (max(0, prompt_tokens) / 1_000_000) * input_price + (
            max(0, completion_tokens) / 1_000_000
        ) * output_price
        return round(cost, 8), known

    def _core_table(self) -> tuple[dict[str, tuple[float, float, float, float]], Any] | None:
        if self._core_loaded:
            return self._core
        self._core_loaded = True
        try:
            from navig.agent.usage_tracker import PRICE_TABLE, model_price_key  # noqa: PLC0415

            self._core = (PRICE_TABLE, model_price_key)
        except Exception as exc:  # noqa: BLE001 — a cost table must never break a call
            logger.debug("router: core price table unavailable (%s)", exc)
            self._core = None
        return self._core


def _match(table: dict[str, tuple[float, float]], model: str) -> tuple[float, float] | None:
    if not table:
        return None
    if model in table:
        return table[model]
    best: tuple[str, tuple[float, float]] | None = None
    for key, pair in table.items():
        if key != "*" and model.startswith(key) and (best is None or len(key) > len(best[0])):
            best = (key, pair)
    if best is not None:
        return best[1]
    return table.get("*")


def _candidates(model: str) -> list[str]:
    """Ids an OpenRouter-style model may be priced under in core's table."""
    out = [model]
    if "/" in model:
        out.append(model.split("/", 1)[1])
    out.extend([candidate.replace(".", "-") for candidate in list(out)])
    seen: list[str] = []
    for item in out:
        if item and item not in seen:
            seen.append(item)
    return seen


def estimate_tokens(value: Any) -> int:
    """A stable 4-characters-per-token estimate (marked ``estimated`` by callers)."""
    if value is None:
        return 0
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            value = str(value)
    return max(0, (len(value) + 3) // 4)


def estimate_prompt_tokens(body: dict[str, Any]) -> int:
    """Estimate input tokens from messages and tool definitions."""
    total = 0
    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        total += 4
        total += estimate_tokens(message.get("content"))
        total += estimate_tokens(message.get("tool_calls"))
    total += estimate_tokens(body.get("system"))
    total += estimate_tokens(body.get("tools"))
    return max(1, total)


def estimate_completion_tokens(response: dict[str, Any]) -> int:
    """Estimate output tokens from a canonical response's visible content."""
    total = 0
    for choice in response.get("choices") or []:
        message = choice.get("message") or {}
        total += estimate_tokens(message.get("content"))
        total += estimate_tokens(message.get("tool_calls"))
    return total


def usage_from_response(response: dict[str, Any]) -> dict[str, int]:
    """Normalise OpenAI- and Anthropic-shaped usage into canonical counts."""
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return {}
    if "input_tokens" in usage or "output_tokens" in usage:
        return {
            "prompt_tokens": int(usage.get("input_tokens") or 0),
            "completion_tokens": int(usage.get("output_tokens") or 0),
            "cache_read_tokens": int(usage.get("cache_read_input_tokens") or 0),
            "cache_write_tokens": int(usage.get("cache_creation_input_tokens") or 0),
        }
    details = usage.get("prompt_tokens_details")
    cached = 0
    if isinstance(details, dict):
        cached = int(details.get("cached_tokens") or 0)
    return {
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "cache_read_tokens": cached,
        "cache_write_tokens": 0,
    }
