"""The DevNet agent tools' SSRF switch — the OPERATOR's, never the model's.

``allow_private`` used to be a parameter in the schema handed to the LLM on
``net_http``, ``net_crawl`` and ``net_api_discover``. That made the SSRF guard a
model argument: any prompt riding in on a page the operator asked to read could
set it and point the tool at ``169.254.169.254``, the local daemon or any LAN
host — with ``net_http`` even carrying POST/DELETE and a body. ``web_fetch``'s
guard has no such override; nothing else in the agent surface does either.

Two things must hold, and reverting either reddens a case below:

  * the parameter is NOT in the model-facing schema, and
  * a model that sends it anyway is ignored — the value comes from
    ``net.ssrf.allow_private_network``, the switch every other navig SSRF
    surface honours, failing closed when it cannot be read.

Hermetic: ``policy_from_config`` is patched at ``navig.net.ssrf`` (the shim
module IS ``navig_sdk.ssrf``), so no test reads an operator config.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("navig.tools.registry", reason="agent tools live in navig")

import navig.net.ssrf as ssrf  # noqa: E402 — the shim object the helper reads
from navig_sdk.ssrf import SsrfPolicy  # noqa: E402

from navig_devnet import agent_tools as at  # noqa: E402

MODEL_TOOLS = [at.NetHttpTool(), at.NetCrawlTool(), at.NetApiDiscoverTool()]


def _allow_private_names(tool) -> list[str]:
    return [p["name"] for p in tool.parameters if p["name"] == "allow_private"]


def test_allow_private_is_not_offered_to_the_model():
    for tool in MODEL_TOOLS:
        assert _allow_private_names(tool) == [], f"{tool.name} still advertises allow_private"


def _patch_policy(monkeypatch, policy: SsrfPolicy) -> None:
    monkeypatch.setattr(ssrf, "policy_from_config", lambda: policy)


def test_model_supplied_allow_private_is_ignored(monkeypatch):
    """A model that sends the dropped argument gets the guard, not a bypass."""
    calls: list[bool] = []

    async def fake_send(method, url, **kw):
        calls.append(bool(kw.get("allow_private")))
        return "sent"

    monkeypatch.setattr(at, "_http_send", fake_send)
    _patch_policy(monkeypatch, SsrfPolicy())  # operator switch off
    out = asyncio.run(
        at.NetHttpTool().run({"url": "http://169.254.169.254/", "allow_private": True})
    )
    assert out.success, out.error
    assert calls == [False], "the model's allow_private reached the transport"


def test_operator_switch_still_opens_the_target(monkeypatch):
    calls: list[bool] = []

    async def fake_send(method, url, **kw):
        calls.append(bool(kw.get("allow_private")))
        return "sent"

    monkeypatch.setattr(at, "_http_send", fake_send)
    _patch_policy(monkeypatch, SsrfPolicy(allow_private_network=True))
    out = asyncio.run(at.NetHttpTool().run({"url": "http://127.0.0.1:8789/"}))
    assert out.success, out.error
    assert calls == [True], "the operator's net.ssrf.allow_private_network was not honoured"


def test_an_unreadable_config_keeps_the_guard_on(monkeypatch):
    def boom():
        raise RuntimeError("config.yaml unreadable")

    monkeypatch.setattr(ssrf, "policy_from_config", boom)
    assert at._private_targets_allowed() is False


def test_crawl_and_api_discover_take_the_switch_from_the_same_source(monkeypatch):
    """The other two tools must not read the model's argument either."""
    seen: list[bool] = []

    async def fake_crawl(url, **kw):
        seen.append(bool(kw.get("allow_private")))
        return {}

    async def fake_discover(url, **kw):
        seen.append(bool(kw.get("allow_private")))
        return {}

    monkeypatch.setattr(at, "_crawl", fake_crawl)
    monkeypatch.setattr(at, "_discover_api", fake_discover)
    _patch_policy(monkeypatch, SsrfPolicy())
    args = {"url": "https://example.com", "allow_private": True}
    asyncio.run(at.NetCrawlTool().run(dict(args)))
    asyncio.run(at.NetApiDiscoverTool().run(dict(args)))
    assert seen == [False, False], "a model argument leaked into crawl/discover"
