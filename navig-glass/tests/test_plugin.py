"""Plugin registration: the module shape and idempotent register()."""

from __future__ import annotations

from navig_glass import plugin


def test_module_def_shape():
    mod = plugin._glass_module_def()
    assert mod.id == "glass"
    assert mod.capability is None  # free — a toggle, never a paywall
    assert "cli:glass" in mod.surfaces
    assert "os-tile:glass" not in mod.surfaces, "no component ships — never declare the stub"
    assert mod.default_enabled is True


def test_register_is_idempotent():
    plugin._REGISTERED = False
    plugin.register()
    assert plugin._REGISTERED is True
    plugin.register()  # second call: no duplicate hook, no exception
    assert plugin._REGISTERED is True
