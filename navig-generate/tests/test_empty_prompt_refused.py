"""An empty brief is refused before any provider is called (it would bill every variant)."""
from __future__ import annotations

import asyncio

import pytest

from navig_generate.media import generation_service as gen


@pytest.mark.parametrize("prompt", ["", "   ", "\n\t", None])
def test_empty_prompt_is_refused_before_any_provider_call(monkeypatch, prompt):
    async def _boom(*_a, **_k):  # the first provider-facing step
        raise AssertionError("a provider was reached with an empty prompt")

    monkeypatch.setattr(gen, "_preflight", _boom)
    with pytest.raises(ValueError, match="prompt is empty"):
        asyncio.run(gen.generate(modality="image", prompt=prompt))


def test_a_real_prompt_passes_the_guard(monkeypatch):
    reached = []

    async def _stop(*_a, **_k):
        reached.append(True)
        raise RuntimeError("stop here")

    monkeypatch.setattr(gen, "_preflight", _stop)
    with pytest.raises(RuntimeError, match="stop here"):
        asyncio.run(gen.generate(modality="image", prompt="a lighthouse"))
    assert reached == [True]
