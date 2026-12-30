"""Resolution, retries, failover, strategies and upstream payload shaping."""

from __future__ import annotations

import pytest
from conftest import anthropic_body, make_registry, openai_body
from navig_router.config import Alias, Provider, Registry, Settings
from navig_router.router import Router
from navig_router.stats import StatsStore
from navig_router.transport import ProviderHTTPError
from navig_router.types import RouterError

ALPHA = "https://alpha.test/v1/chat/completions"
BETA = "https://beta.test/v1/chat/completions"
GAMMA = "https://gamma.test/v1/messages"
FREE = "http://127.0.0.1:9/v1/chat/completions"

BODY = {"model": "t/fast", "messages": [{"role": "user", "content": "hello"}]}


def test_alias_resolution_keeps_the_declared_order(make_router):
    router = make_router()
    plan = router.plan("t/fast", body=BODY)
    assert plan.alias is not None and plan.alias.name == "t/fast"
    assert [target.label for target in plan.targets] == ["alpha/alpha-fast-1", "beta/beta-fast-1"]


def test_direct_provider_model_and_alias_overrides(make_router):
    router = make_router()
    assert [t.label for t in router.plan("beta/fast").targets] == ["beta/beta-fast-1"]
    assert [t.label for t in router.plan("t/fast", allow_fallback=False).targets] == [
        "alpha/alpha-fast-1"]


def test_an_unknown_model_lists_the_aliases(make_router):
    router = make_router()
    with pytest.raises(RouterError) as caught:
        router.plan("does/not-exist")
    assert caught.value.code == "model_not_found"
    assert "t/fast" in str(caught.value.details)


def test_a_disabled_provider_is_skipped_not_fatal(make_router):
    import dataclasses

    registry = make_registry()
    providers = dict(registry.providers)
    providers["beta"] = dataclasses.replace(providers["beta"], enabled=False)
    router = make_router(Registry(providers, registry.aliases, registry.settings, "test"))
    plan = router.plan("t/fast", body=BODY)
    assert [t.provider.id for t in plan.targets] == ["alpha"]
    with pytest.raises(RouterError) as caught:
        router.plan("t/solo")
    assert caught.value.code == "no_enabled_targets"


def test_a_claude_model_id_passes_through_to_anthropic(make_router):
    registry = make_registry()
    providers = dict(registry.providers)
    providers["anthropic"] = Provider(
        id="anthropic", base_url="https://api.anthropic.com", api="anthropic",
        key_ref="vault:anthropic", models={"claude-sonnet-4-6": "claude-sonnet-4-6"},
    )
    router = make_router(Registry(providers, registry.aliases, registry.settings, "test"))
    plan = router.plan("claude-made-up-9")
    assert [t.label for t in plan.targets] == ["anthropic/claude-made-up-9"]


async def test_failover_to_the_next_provider(make_router, transport):
    transport.on(ALPHA, ProviderHTTPError(500, "boom", code="server_error"))
    transport.on(BETA, openai_body("from beta"))
    router = make_router(make_registry(retries=0))
    outcome = await router.complete(BODY)
    assert outcome.target.provider.id == "beta"
    assert outcome.response["choices"][0]["message"]["content"] == "from beta"
    assert len(outcome.attempts) == 2
    assert outcome.response["model"] == "t/fast"


async def test_retries_with_exponential_backoff_before_success(make_router, transport, sleeps):
    transport.queue(ALPHA, [
        ProviderHTTPError(500, "first", code="server_error"),
        ProviderHTTPError(503, "second", code="server_error"),
        openai_body("third time"),
    ])
    router = make_router()
    outcome = await router.complete(BODY)
    assert outcome.response["choices"][0]["message"]["content"] == "third time"
    assert len(transport.calls) == 3
    assert sleeps == [0.01, 0.02]


async def test_a_401_is_not_retried_and_fails_over(make_router, transport):
    transport.on(ALPHA, ProviderHTTPError(401, "bad key", code="invalid_api_key"))
    transport.on(BETA, openai_body("beta"))
    router = make_router()
    outcome = await router.complete(BODY)
    assert outcome.target.provider.id == "beta"
    assert [call["url"] for call in transport.calls] == [ALPHA, BETA]


async def test_a_timeout_fails_over_after_retries(make_router, transport, sleeps):
    transport.on(ALPHA, ProviderHTTPError(504, "took too long", code="timeout"))
    transport.on(BETA, openai_body("beta"))
    router = make_router()
    outcome = await router.complete(BODY)
    assert outcome.target.provider.id == "beta"
    assert len([call for call in transport.calls if call["url"] == ALPHA]) == 3
    assert sleeps == [0.01, 0.02]


async def test_a_missing_key_skips_the_provider_without_a_call(make_router, transport, secrets):
    secrets.values.pop("alpha")
    transport.on(BETA, openai_body("beta"))
    router = make_router(make_registry(retries=0))
    outcome = await router.complete(BODY)
    assert outcome.target.provider.id == "beta"
    assert [call["url"] for call in transport.calls] == [BETA]
    assert outcome.attempts[0].code == "provider_key_missing"


async def test_every_target_failing_is_one_router_error(make_router, transport):
    transport.on(ALPHA, ProviderHTTPError(500, "a", code="server_error"))
    transport.on(BETA, ProviderHTTPError(500, "b", code="server_error"))
    router = make_router(make_registry(retries=0))
    with pytest.raises(RouterError) as caught:
        await router.complete(BODY)
    assert caught.value.status in (500, 502)
    summary = router.stats.summary()
    assert summary["totals"]["requests"] == 1
    assert summary["totals"]["errors"] == 1


def test_cheapest_strategy_uses_the_price_table(make_router):
    router = make_router()
    plan = router.plan("t/cheap", body=BODY)
    assert plan.strategy == "cheapest"
    assert [t.label for t in plan.targets] == ["beta/beta-fast-1", "alpha/alpha-slow-1"]


def test_a_request_can_override_the_alias_strategy(make_router):
    router = make_router()
    plan = router.plan("t/cheap", strategy="priority", body=BODY)
    assert [t.label for t in plan.targets] == ["alpha/alpha-slow-1", "beta/beta-fast-1"]


def test_lowest_latency_uses_recorded_stats(make_router, tmp_path):
    stats = StatsStore(tmp_path / "latency-stats")
    for provider, model, latency in (("alpha", "alpha-fast-1", 900),
                                     ("beta", "beta-fast-1", 40)):
        stats.record({
            "provider": provider, "model": model, "status": "ok",
            "latency_ms": latency, "prompt_tokens": 1, "completion_tokens": 1,
            "cost_usd": 0.0, "requested_model": "t/fast", "alias": "t/fast",
        })
    router = make_router(stats=stats)
    plan = router.plan("t/fast", strategy="lowest-latency", body=BODY)
    assert [t.label for t in plan.targets] == ["beta/beta-fast-1", "alpha/alpha-fast-1"]


def test_round_robin_rotates_and_persists(make_router):
    router = make_router()
    first = router.plan("t/fast", strategy="round-robin", body=BODY)
    second = router.plan("t/fast", strategy="round-robin", body=BODY)
    assert first.targets[0].provider.id == "alpha"
    assert second.targets[0].provider.id == "beta"


def test_no_fallback_is_honoured(make_router):
    router = make_router()
    assert len(router.plan("t/fast", allow_fallback=False).targets) == 1


async def test_the_upstream_model_map_is_applied(make_router, transport):
    transport.on(ALPHA, openai_body())
    router = make_router()
    await router.complete(BODY)
    assert transport.calls[0]["payload"]["model"] == "alpha-fast-1"
    assert transport.calls[0]["headers"]["Authorization"] == "Bearer sk-alpha-secret"


async def test_an_anthropic_provider_gets_anthropic_wire(make_router, transport):
    transport.on(GAMMA, anthropic_body("from claude"))
    router = make_router()
    outcome = await router.complete({**BODY, "model": "t/smart"})
    call = transport.calls[0]
    assert call["url"] == GAMMA
    assert call["headers"]["x-api-key"] == "sk-gamma-secret"
    assert call["headers"]["anthropic-version"] == "2023-06-01"
    assert call["payload"]["model"] == "claude-test-1"
    assert "messages" in call["payload"] and "max_tokens" in call["payload"]
    assert outcome.response["choices"][0]["message"]["content"] == "from claude"
    assert outcome.response["model"] == "t/smart"


async def test_an_openai_reasoning_model_gets_max_completion_tokens(transport, secrets, tmp_path):
    secrets.values["openai"] = "sk-openai"
    providers = {
        "openai": Provider(
            id="openai", base_url="https://api.openai.test/v1", api="openai",
            key_ref="vault:openai", models={"gpt-5": "gpt-5"},
        )
    }
    aliases = {"t/gpt5": Alias("t/gpt5", ("openai/gpt-5",))}
    settings = Settings(retries=0, timeout=5)
    registry = Registry(providers, aliases, settings, "test")
    transport.on("https://api.openai.test/v1/chat/completions", openai_body())
    router = Router(registry, transport=transport, secrets=secrets,
                    stats=StatsStore(tmp_path / "stats"))
    await router.complete({"model": "t/gpt5", "messages": [{"role": "user", "content": "hi"}],
                           "max_tokens": 50, "temperature": 0.7})
    payload = transport.calls[0]["payload"]
    assert payload["max_completion_tokens"] == 50
    assert "max_tokens" not in payload
    assert "temperature" not in payload
