"""Plugin wiring: the module tile and the two chat seams are registered, once, and only
where the capability can actually work."""

from __future__ import annotations

import navig_display.plugin as plugin


def test_the_module_is_free_and_documents_the_verb():
    definition = plugin._display_module_def()
    assert definition.id == "display"
    assert definition.capability is None
    assert definition.surfaces == ["cli:display"]
    assert definition.default_enabled is True


def test_registration_is_a_no_op_where_ddc_cannot_work(monkeypatch):
    monkeypatch.setattr(plugin, "_REGISTERED", False)
    monkeypatch.setattr(plugin.ddc, "platform_supported", lambda: False)
    chat: list[bool] = []
    monkeypatch.setattr(plugin, "_register_chat", lambda: chat.append(True))

    plugin.register()

    assert chat == []
    assert plugin._REGISTERED is True


def test_registration_wires_the_module_and_the_chat_seams(monkeypatch):
    monkeypatch.setattr(plugin, "_REGISTERED", False)
    monkeypatch.setattr(plugin.ddc, "platform_supported", lambda: True)
    registered: list[object] = []
    chat: list[bool] = []

    import navig.modules.registry as registry

    monkeypatch.setattr(registry, "register_module", registered.append)
    monkeypatch.setattr(plugin, "_register_chat", lambda: chat.append(True))

    plugin.register()

    assert [definition.id for definition in registered] == ["display"]
    assert chat == [True]


def test_register_is_idempotent(monkeypatch):
    plugin._REGISTERED = True
    calls: list[object] = []
    monkeypatch.setattr(plugin, "_register_chat", lambda: calls.append(True))
    monkeypatch.setattr(plugin.ddc, "platform_supported", lambda: True)

    plugin.register()

    assert calls == []
