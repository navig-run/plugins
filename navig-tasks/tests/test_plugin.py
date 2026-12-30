"""The plugin definition and the house rules it must not quietly drop."""

from __future__ import annotations

from navig_tasks import plugin


def test_the_module_is_the_tasks_tile_and_keeps_the_builtin_fields():
    module = plugin.module_def()
    assert module.id == "tasks"
    assert module.label == "Tasks"
    assert module.source == "plugin"
    assert "os-tile:tasks" in module.surfaces
    assert "cli:tasks" in module.surfaces
    assert module.app_category == "Life"
    assert module.category == "grow"
    assert module.icon == "list-checks"
    assert module.default_enabled is True
    assert module.about and module.features


def test_register_is_safe_to_call_more_than_once():
    plugin.register()
    plugin.register()
    module = plugin.module_def()
    assert module.id == "tasks"
