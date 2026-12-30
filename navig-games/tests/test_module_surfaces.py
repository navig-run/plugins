"""The games module owns its agent toolset, so disabling the module drops its tools."""

from __future__ import annotations

import pytest

pytest.importorskip("navig.modules.registry", reason="module registry needs navig")


def test_every_registered_toolset_is_a_declared_surface(monkeypatch):
    import navig.agent.agent_tool_registry as atr
    from navig_games import agent_tools, plugin

    toolsets: set[str] = set()

    class _Reg:
        def register(self, _tool, *, toolset, **_kw):
            toolsets.add(toolset)

    monkeypatch.setattr(atr, "get_agent_tool_registry", lambda: _Reg())
    agent_tools.register_games_tools()
    declared = {s.split(":", 1)[1] for s in plugin._games_module_def().surfaces if s.startswith("toolset:")}
    assert toolsets and toolsets <= declared


def test_disabled_games_module_gates_the_games_toolset(monkeypatch):
    from navig.modules.registry import ModuleRegistry
    from navig_games import plugin

    reg = ModuleRegistry()
    reg._ensure()
    d = plugin._games_module_def()
    reg._defs[d.id] = d
    monkeypatch.setattr(reg, "is_enabled", lambda mid, space_dir=None: mid != "games")
    assert "games" in reg.disabled_surfaces("toolset")
