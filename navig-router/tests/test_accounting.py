"""Usage, cost, latency aggregates and a log that cannot leak a prompt or a key."""

from __future__ import annotations

import json

import pytest
from conftest import anthropic_body, make_registry, openai_body
from navig_router.stats import StatsStore
from navig_router.transport import ProviderHTTPError
from navig_router.types import RouterError

ALPHA = "https://alpha.test/v1/chat/completions"
BETA = "https://beta.test/v1/chat/completions"
GAMMA = "https://gamma.test/v1/messages"


async def test_usage_and_cost_are_accounted(make_router, transport):
    transport.on(ALPHA, openai_body("hello"))
    router = make_router()
    outcome = await router.complete(
        {"model": "t/fast", "messages": [{"role": "user", "content": "hi"}]})
    assert outcome.usage.prompt_tokens == 10
    assert outcome.usage.completion_tokens == 5
    assert outcome.usage.estimated is False
    assert outcome.usage.cost_usd == pytest.approx(15 / 1_000_000)
    summary = router.stats.summary()
    assert summary["totals"]["requests"] == 1
    assert summary["totals"]["prompt_tokens"] == 10
    assert summary["providers"]["alpha"]["requests"] == 1
    assert summary["aliases"]["t/fast"]["requests"] == 1
    assert summary["providers"]["alpha"]["latency"]["count"] == 1
    log = router.stats.recent(1)[0]
    assert log["cost_usd"] == pytest.approx(15 / 1_000_000)
    assert log["alias"] == "t/fast"


async def test_anthropic_usage_and_cache_reads(make_router, transport):
    response = anthropic_body("from claude")
    response["usage"] = {"input_tokens": 12, "output_tokens": 7,
                         "cache_read_input_tokens": 4}
    transport.on(GAMMA, response)
    router = make_router()
    outcome = await router.complete({"model": "t/smart",
                                     "messages": [{"role": "user", "content": "hi"}]})
    assert outcome.usage.prompt_tokens == 12
    assert outcome.usage.completion_tokens == 7
    assert outcome.usage.cache_read_tokens == 4
    expected = (12 / 1_000_000) * 3.0 + (7 / 1_000_000) * 15.0
    assert outcome.usage.cost_usd == pytest.approx(expected)


async def test_missing_usage_is_estimated_and_marked(make_router, transport):
    transport.on(ALPHA, openai_body("hello there", usage=False))
    router = make_router()
    outcome = await router.complete(
        {"model": "t/fast", "messages": [{"role": "user", "content": "a prompt"}]})
    assert outcome.usage.estimated is True
    assert outcome.usage.prompt_tokens > 0
    assert outcome.usage.completion_tokens > 0
    assert router.stats.recent(1)[0]["estimated"] is True


async def test_a_provider_error_is_redacted_in_the_log_and_the_answer(make_router, transport):
    transport.on(ALPHA, ProviderHTTPError(
        500, "upstream rejected key sk-secret-123456", code="server_error"))
    transport.on(BETA, ProviderHTTPError(
        500, "also sk-other-999999", code="server_error"))
    router = make_router(make_registry(retries=0))
    with pytest.raises(RouterError) as caught:
        await router.complete({"model": "t/fast", "messages": [
            {"role": "user", "content": "my private prompt"}]})
    assert "sk-secret-123456" not in str(caught.value)
    text = (router.stats.data_root / "requests.jsonl").read_text(encoding="utf-8")
    assert "sk-secret-123456" not in text
    assert "sk-other-999999" not in text
    assert "my private prompt" not in text
    assert "***" in text


async def test_the_log_never_contains_the_prompt_or_the_completion(make_router, transport):
    transport.on(ALPHA, openai_body("the model answer"))
    router = make_router()
    await router.complete({"model": "t/fast", "messages": [
        {"role": "user", "content": "the private prompt"}]})
    text = (router.stats.data_root / "requests.jsonl").read_text(encoding="utf-8")
    assert "the private prompt" not in text
    assert "the model answer" not in text
    row = json.loads(text.splitlines()[0])
    assert set(row) == {
        "ts", "request_id", "requested_model", "alias", "strategy", "provider", "model",
        "status", "stream", "attempts", "retried", "latency_ms", "prompt_tokens",
        "completion_tokens", "total_tokens", "cost_usd", "estimated", "client", "error",
    }


def test_recent_is_newest_first(tmp_path):
    stats = StatsStore(tmp_path / "stats")
    for index in range(3):
        stats.record({"provider": "p", "model": "m", "status": "ok", "latency_ms": index,
                      "prompt_tokens": 1, "completion_tokens": 1, "cost_usd": 0.0,
                      "request_id": f"r{index}"})
    recent = stats.recent(2)
    assert [row["request_id"] for row in recent] == ["r2", "r1"]


def test_latency_and_round_robin_persist(tmp_path):
    stats = StatsStore(tmp_path / "stats")
    stats.record({"provider": "p", "model": "m", "status": "ok", "latency_ms": 120,
                  "prompt_tokens": 1, "completion_tokens": 1, "cost_usd": 0.0})
    assert stats.latency_ms("p", "m") == 120.0
    assert [stats.next_round_robin("k", 3) for _ in range(4)] == [0, 1, 2, 0]
    assert StatsStore(tmp_path / "stats").latency_ms("p", "m") == 120.0


def test_the_log_rotates_at_the_configured_size(tmp_path):
    stats = StatsStore(tmp_path / "stats", max_entries=50)
    for index in range(160):
        stats.record({"provider": "p", "model": "m", "status": "ok", "latency_ms": 1,
                      "prompt_tokens": 1, "completion_tokens": 1, "cost_usd": 0.0,
                      "request_id": f"r{index}"})
    lines = (tmp_path / "stats" / "requests.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 151
    assert json.loads(lines[-1])["request_id"] == "r159"
