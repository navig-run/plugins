"""Packaging and wiring contracts: entry points, skill, schemas, module, agent and MCP.

These are the tests that catch "the code works but NAVIG cannot see it": a typo in an entry
point, a skill that is not shipped in the wheel, a capability referencing a schema file that
does not exist, or an MCP tool that violates the catalogue's definition budget.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = PLUGIN_ROOT / "navig_youtube_music" / "schemas"


def pyproject():
    return tomllib.loads((PLUGIN_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def resolve_dotted(target: str):
    import importlib

    module_name, _, attr = target.partition(":")
    module = importlib.import_module(module_name)
    return getattr(module, attr) if attr else module


def test_the_package_declares_standalone_mode_and_its_console_script():
    data = pyproject()
    assert data["tool"]["navig"]["mode"] == "standalone"
    assert data["project"]["scripts"]["navig-youtube-music"] == "navig_youtube_music.cli:main"
    dependencies = " ".join(data["project"]["dependencies"])
    assert "navig-sdk" in dependencies
    assert "navig-vault" in dependencies
    assert not any(dep.strip() == "navig" for dep in data["project"]["dependencies"])


def test_every_entry_point_resolves():
    data = pyproject()
    entry_points = data["project"]["entry-points"]
    assert entry_points["navig.commands"]["music"] == (
        "navig_youtube_music.commands.music:music_app"
    )
    assert entry_points["navig.plugins"]["music"] == "navig_youtube_music.plugin"
    app = resolve_dotted(entry_points["navig.commands"]["music"])
    import typer

    assert isinstance(app, typer.Typer), "navig mounts the entry point as a Typer app"
    plugin = resolve_dotted(entry_points["navig.plugins"]["music"])
    assert callable(plugin.register)
    resolve_dotted(data["project"]["scripts"]["navig-youtube-music"])


def test_skills_are_shipped_and_multilingual():
    package_data = pyproject()["tool"]["setuptools"]["package-data"]["navig_youtube_music"]
    assert any("skills" in pattern for pattern in package_data)
    skill = (PLUGIN_ROOT / "navig_youtube_music" / "skills" / "music-control" / "SKILL.md")
    text = skill.read_text(encoding="utf-8")
    assert text.startswith("---")
    frontmatter = text.split("---", 2)[1]
    assert "name: music-control" in frontmatter
    assert "activation_keywords:" in frontmatter
    for language in ("ru", "fr"):
        line = next(
            (entry for entry in frontmatter.splitlines()
             if entry.startswith(f"activation_keywords_{language}:")),
            "",
        )
        assert line, f"missing {language} activation pack"
        words = json.loads(line.split(":", 1)[1].strip())
        assert words
        assert all(word == word.lower() for word in words)


def test_schemas_ship_and_parse():
    package_data = pyproject()["tool"]["setuptools"]["package-data"]["navig_youtube_music"]
    assert any("schemas" in pattern for pattern in package_data)
    files = sorted(SCHEMAS.glob("*.json"))
    assert len(files) >= 8
    for path in files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload.get("$schema", "").startswith("http://json-schema.org")
        assert payload.get("title")


def test_every_capability_schema_reference_exists():
    from navig_youtube_music import capabilities as caps

    for capability in caps.CATALOGUE:
        for reference in (capability.input_schema, capability.output_schema):
            filename = Path(reference.split("#", 1)[0]).name
            assert (SCHEMAS / filename).exists(), f"{capability.id} -> {reference}"
            if "#/" in reference:
                fragment = reference.split("#/", 1)[1]
                payload = json.loads((SCHEMAS / filename).read_text(encoding="utf-8"))
                definitions = payload.get("$defs") or payload.get("definitions") or {}
                assert fragment in definitions, f"{reference} has no definition {fragment}"


def test_module_registration_uses_the_existing_registry_without_a_new_runtime():
    pytest.importorskip("navig")
    import navig_youtube_music.plugin as plugin

    plugin.register()
    plugin.register()  # idempotent
    from navig.modules.registry import get_registry

    registry = get_registry()
    registry.discover()
    module = registry.get("music")
    assert module is not None
    assert module.surfaces == ["cli:music"]
    assert module.source == "plugin"


def test_agent_tools_register_on_the_music_toolset():
    pytest.importorskip("navig")
    from navig_youtube_music.agent_tools import register_music_tools

    register_music_tools()
    from navig.agent.agent_tool_registry import get_agent_tool_registry

    entries = getattr(get_agent_tool_registry(), "_entries", {})
    expected = {
        "music_status", "music_now_playing", "music_search", "music_play", "music_pause",
        "music_next", "music_queue", "music_playlists", "music_export",
        "music_download", "music_upload", "music_import", "music_library", "music_player", "music_vibe",
    }
    assert expected <= set(entries)
    for name in expected:
        assert entries[name].toolset == "music"
    assert entries["music_play"].tool_ref.safety == "moderate"
    assert entries["music_status"].tool_ref.safety == "safe"
    assert entries["music_import"].tool_ref.safety == "safe"
    assert entries["music_upload"].tool_ref.safety == "moderate"
    assert entries["music_library"].tool_ref.safety == "moderate"
    assert entries["music_player"].tool_ref.safety == "moderate"
    assert entries["music_vibe"].tool_ref.safety == "moderate"


def test_mcp_bundle_advertises_a_complete_typed_surface():
    pytest.importorskip("navig")
    from navig.mcp.annotations import annotate_tools
    from navig.mcp.catalogue_audit import SIBLING_TOOL, STATES_RESULT
    from navig.mcp.tools import music

    server = SimpleNamespace(tools={}, _tool_handlers={}, _tool_safety={})
    music.register(server)
    assert len(server.tools) == 15
    assert set(server.tools) == set(server._tool_handlers)
    assert set(server.tools) == set(server._tool_safety)
    annotate_tools(server.tools, server._tool_safety)
    for name, tool in server.tools.items():
        assert tool["annotations"]["readOnlyHint"] is (server._tool_safety[name] == "safe")
        assert tool["inputSchema"].get("additionalProperties") is False
        for parameter in tool["inputSchema"].get("properties", {}).values():
            assert parameter.get("description"), f"{name}: undocumented parameter"
        description = tool["description"]
        assert SIBLING_TOOL.search(description), f"{name} names no sibling tool"
        assert STATES_RESULT.search(description), f"{name} does not state its result"


def test_mcp_bundle_is_registered_by_the_shared_registry():
    pytest.importorskip("navig")
    from navig.mcp.tools import all_bundles, bundle_name

    names = {bundle_name(bundle) for bundle in all_bundles()}
    assert "music" in names
    assert "perplexity" in names, "adding a bundle must not drop an existing one"


def test_missing_plugin_degrades_the_mcp_handlers_to_an_install_hint(monkeypatch):
    pytest.importorskip("navig")
    from navig.mcp.tools import music

    monkeypatch.setattr(music, "_service", lambda: None)
    result = music._tool_music_status(SimpleNamespace(), {})
    assert result["ok"] is False
    assert "pip install navig-youtube-music" in result["error"]


def test_plugin_does_not_import_core_privates():
    """The repo guard scans plugins/; this keeps the rule visible where the plugin lives."""
    import re

    offenders = []
    for path in (PLUGIN_ROOT / "navig_youtube_music").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"^from navig\.[\w.]+ import (_\w+)", text, re.M):
            offenders.append((path.name, match.group(1)))
    assert offenders == []
