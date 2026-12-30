"""The module definition, registration and route mounting."""

from __future__ import annotations

from types import SimpleNamespace

from aiohttp import web
from navig_router import plugin


def test_the_module_is_free_and_gated_on_the_gateway():
    module = plugin.module_def()
    assert module.id == "router"
    assert module.capability is None
    assert module.surfaces == ["cli:router"]
    assert module.default_enabled is True
    assert module.requires == ["gateway"]
    assert {field["key"] for field in module.settings_schema} == {
        "strategy", "retries", "auth_enabled"}


def test_register_is_idempotent_and_wires_the_hook(monkeypatch):
    calls: dict[str, object] = {}

    def fake_register_module(module):
        calls["module"] = module

    def fake_register_hook(name, handler):
        calls["hook"] = (name, handler)

    import navig.core.hooks as hooks
    import navig.modules.registry as registry

    monkeypatch.setattr(registry, "register_module", fake_register_module)
    monkeypatch.setattr(hooks, "register_hook", fake_register_hook)
    monkeypatch.setattr(plugin, "_REGISTERED", False)
    plugin.register()
    plugin.register()
    assert calls["module"].id == "router"
    assert calls["hook"][0] == "gateway:register_routes"
    assert calls["hook"][1] is plugin._register_routes


def test_the_routes_mount_on_an_app(monkeypatch):
    import navig.modules.gate as gate

    monkeypatch.setattr(gate, "requires_module", lambda _id: (lambda handler: handler))
    app = web.Application()
    plugin._register_routes(SimpleNamespace(context={"app": app}))
    paths = {resource.canonical for resource in app.router.resources()}
    assert {
        "/v1/chat/completions", "/v1/messages", "/v1/messages/count_tokens",
        "/v1/models", "/router/health",
    } <= paths


def test_registration_without_an_app_is_a_noop():
    assert plugin._register_routes(SimpleNamespace(context={})) is None
    assert plugin._register_routes(SimpleNamespace(context=None)) is None
