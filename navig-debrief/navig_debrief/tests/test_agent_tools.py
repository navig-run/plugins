"""The agent tool: two front doors, one code path, never raises."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from navig_debrief.agent_tools import DebriefBuildTool
from navig_debrief.tests.conftest import write_session


def test_tool_builds_report_and_presentation_into_one_manifest(
    dsh_root: Path, session_records: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NAVIG_DEBRIEF_DIR", str(tmp_path / "out"))
    write_session(dsh_root, session_records)
    tool = DebriefBuildTool()
    result = asyncio.run(tool.run({"presentation": True}))
    assert result.success, result.error
    manifest = result.output
    # Same folder, merged manifest: both artifacts in one result.
    assert manifest["report"]
    assert manifest["presentation"]
    assert Path(manifest["presentation"]).is_file()
    assert Path(manifest["report"]).is_file()
    assert manifest["presentationMode"] == "completed"
    assert len(manifest["presentationSlides"]) >= 3


def test_tool_default_stays_report_only(
    dsh_root: Path, session_records: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NAVIG_DEBRIEF_DIR", str(tmp_path / "out"))
    write_session(dsh_root, session_records)
    tool = DebriefBuildTool()
    result = asyncio.run(tool.run({}))
    assert result.success, result.error
    assert result.output["report"]
    assert "presentation" not in result.output


def test_tool_failure_is_a_result_not_an_exception(
    dsh_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NAVIG_DEBRIEF_DIR", str(tmp_path / "out"))
    tool = DebriefBuildTool()
    result = asyncio.run(tool.run({}))
    assert not result.success
    assert result.error and "session" in result.error.lower()


def test_tool_parameters_cover_the_new_surface() -> None:
    names = {p["name"] for p in DebriefBuildTool.parameters}
    assert {"session", "story", "shots", "presentation", "presentation_spec",
            "profile", "technical"} <= names
    # JSON-schema-shaped entries, as the registry expects.
    assert all("type" in p and "required" in p for p in DebriefBuildTool.parameters)


def test_tool_result_is_json_serializable(
    dsh_root: Path, session_records: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NAVIG_DEBRIEF_DIR", str(tmp_path / "out"))
    write_session(dsh_root, session_records)
    result = asyncio.run(DebriefBuildTool().run({"presentation": True}))
    assert result.success
    json.dumps(result.output)  # the agent layer round-trips this
