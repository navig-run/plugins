"""CLI contract: honest exit codes, no silent success."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_debrief.commands.debrief import debrief_app
from navig_debrief.tests.conftest import write_session

runner = CliRunner()


def test_list_shows_titles(dsh_root: Path, session_records: list) -> None:
    write_session(dsh_root, session_records)
    result = runner.invoke(debrief_app, ["list"])
    assert result.exit_code == 0, result.stdout
    assert "Test session" in result.stdout


def test_list_ends_with_the_command_that_opens_one(
    dsh_root: Path, session_records: list
) -> None:
    """The list exists to pick a session; it must say how to open the one you picked."""
    write_session(dsh_root, session_records)
    result = runner.invoke(debrief_app, ["list"])
    assert result.exit_code == 0, result.stdout
    assert "navig debrief open <id>" in result.stdout


def test_list_json_output_stays_machine_readable(
    dsh_root: Path, session_records: list
) -> None:
    """--json is parsed by scripts: no footer, no table, just the payload."""
    write_session(dsh_root, session_records)
    result = runner.invoke(debrief_app, ["list", "--json"])
    assert result.exit_code == 0, result.stdout
    assert "Next:" not in result.stdout
    assert json.loads(result.stdout)


def test_build_html_only(tmp_path: Path, dsh_root: Path, session_records: list) -> None:
    write_session(dsh_root, session_records)
    out = tmp_path / "debrief"
    result = runner.invoke(debrief_app, ["build", "--no-shots", "--out", str(out)])
    assert result.exit_code == 0, result.stdout
    assert (out / "index.html").is_file()
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["session"]["title"] == "Test session"
    assert "timeline" in manifest["sections"]


def test_build_json_output(tmp_path: Path, dsh_root: Path, session_records: list) -> None:
    write_session(dsh_root, session_records)
    result = runner.invoke(
        debrief_app, ["build", "--no-shots", "--json", "--out", str(tmp_path / "r")]
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["stats"]["toolCalls"] == 3


def test_missing_session_exits_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "empty"))
    result = runner.invoke(debrief_app, ["build", "--no-shots"])
    assert result.exit_code == 2
    assert "no DSH sessions" in result.stdout


def test_invalid_story_exits_2(tmp_path: Path, dsh_root: Path, session_records: list) -> None:
    write_session(dsh_root, session_records)
    story = tmp_path / "story.json"
    story.write_text(json.dumps({"sections": [{"id": "x", "kind": "nope", "title": "x"}]}), encoding="utf-8")
    result = runner.invoke(debrief_app, ["build", "--no-shots", "--story", str(story)])
    assert result.exit_code == 2
    assert "not one of" in result.stdout


def test_shot_without_browser_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dsh_root: Path, session_records: list
) -> None:
    write_session(dsh_root, session_records)
    monkeypatch.setattr("navig_debrief.commands.debrief.service.shots_available", lambda: False)
    result = runner.invoke(debrief_app, ["shot"])
    assert result.exit_code == 1
    assert "no Edge/Chrome" in result.stdout


# --------------------------------------------------------------------------- #
# the group's own action: presentations
# --------------------------------------------------------------------------- #


def test_bare_debrief_builds_the_presentation(
    tmp_path: Path, dsh_root: Path, session_records: list
) -> None:
    """The primary UX: no subcommand → a deck of the last session, not help."""
    write_session(dsh_root, session_records)
    out = tmp_path / "deck"
    result = runner.invoke(debrief_app, ["--out", str(out), "--no-capture"])
    assert result.exit_code == 0, result.stdout
    assert "presentation built" in result.stdout
    assert (out / "presentation.html").is_file()
    assert (out / "presentation.json").is_file()


@pytest.mark.parametrize(
    "args",
    [
        ["--out", "deck", "--no-capture", "--open"],
        ["--json", "--out", "deck", "--no-capture", "--open"],
        ["build", "--no-shots", "--out", "deck", "--open"],
    ],
)
def test_open_with_a_relative_out_opens_a_file_uri(
    tmp_path: Path,
    dsh_root: Path,
    session_records: list,
    monkeypatch: pytest.MonkeyPatch,
    args: list,
) -> None:
    """`--out ./deck --open` wrote the file, then failed on a relative `as_uri()`."""
    write_session(dsh_root, session_records)
    monkeypatch.chdir(tmp_path)
    opened: list = []
    monkeypatch.setattr(
        "navig_debrief.commands.debrief.webbrowser.open", lambda uri: opened.append(uri)
    )
    result = runner.invoke(debrief_app, args)
    assert result.exit_code == 0, result.stdout
    assert len(opened) == 1
    assert opened[0].startswith("file://")
    assert Path(tmp_path / "deck").resolve().as_uri() in opened[0]


def test_bare_debrief_json_is_machine_readable(
    tmp_path: Path, dsh_root: Path, session_records: list
) -> None:
    write_session(dsh_root, session_records)
    result = runner.invoke(
        debrief_app, ["--json", "--no-capture", "--out", str(tmp_path / "d")]
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["presentationMode"] == "completed"
    assert len(payload["presentationSlides"]) >= 3


def test_session_flag_selects_the_target(
    tmp_path: Path, dsh_root: Path, session_records: list
) -> None:
    write_session(dsh_root, session_records)
    result = runner.invoke(
        debrief_app,
        ["--session", "test-0001", "--no-capture", "--out", str(tmp_path / "d")],
    )
    assert result.exit_code == 0, result.stdout
    assert "Test session" in result.stdout  # the --session target's title, in the table


def test_plan_flag_renders_a_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from navig_debrief.presentation import plan_skeleton

    monkeypatch.setattr(
        "navig_debrief.narrate.author_plan",
        lambda prompt: plan_skeleton(prompt),
    )
    out = tmp_path / "plan"
    result = runner.invoke(
        debrief_app,
        ["--plan", "A widget that greets visitors", "--out", str(out)],
    )
    assert result.exit_code == 0, result.stdout
    assert "proposed — not implemented" in result.stdout
    assert "proposal presentation built" in result.stdout
    html = (out / "presentation.html").read_text(encoding="utf-8")
    assert 'data-mode="plan"' in html
    assert 'class="plan-band"' in html


def test_plan_with_completed_presentation_exits_2(
    tmp_path: Path, dsh_root: Path, session_records: list
) -> None:
    write_session(dsh_root, session_records)
    spec = tmp_path / "p.json"
    spec.write_text(
        json.dumps({"title": "Done", "slides": [{"kind": "hero", "headline": "h"}]}),
        encoding="utf-8",
    )
    result = runner.invoke(
        debrief_app, ["--plan", "x", "--presentation", str(spec)]
    )
    assert result.exit_code == 2
    assert "completed deck" in result.stdout


def test_plan_presentation_media_resolve_beside_the_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan deck's relative media resolve next to its presentation.json, not the CWD."""
    spec_dir = tmp_path / "spec"
    (spec_dir / "media").mkdir(parents=True)
    (spec_dir / "media" / "screen.png").write_bytes(b"\x89PNG\r\n\x1a\n plan-shot")
    spec = spec_dir / "plan.json"
    spec.write_text(
        json.dumps(
            {
                "title": "Proposal",
                "mode": "plan",
                "slides": [
                    {"kind": "hero", "headline": "h"},
                    {
                        "kind": "showcase",
                        "title": "look",
                        "media": {"src": "media/screen.png", "label": "screen"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    out = tmp_path / "plan-out"
    result = runner.invoke(
        debrief_app, ["--plan", "x", "--presentation", str(spec), "--out", str(out)]
    )
    assert result.exit_code == 0, result.stdout
    saved = json.loads((out / "presentation.json").read_text(encoding="utf-8"))
    showcase = next(s for s in saved["slides"] if s["kind"] == "showcase")
    assert showcase["media"]["src"].startswith("shots/")
    assert (out / showcase["media"]["src"]).read_bytes().endswith(b"plan-shot")


def test_plan_and_story_conflict_exits_2(
    tmp_path: Path, dsh_root: Path, session_records: list
) -> None:
    write_session(dsh_root, session_records)
    story = tmp_path / "s.json"
    story.write_text("{}", encoding="utf-8")
    result = runner.invoke(debrief_app, ["--plan", "x", "--story", str(story)])
    assert result.exit_code == 2
    assert "--story enriches completed sessions" in result.stdout


def test_unknown_profile_exits_2(tmp_path: Path) -> None:
    result = runner.invoke(debrief_app, ["--profile", "cinema", "--out", str(tmp_path / "d")])
    assert result.exit_code == 2
    assert "standard or board" in result.stdout


def test_pptx_export_exits_2_with_the_real_reason(
    tmp_path: Path, dsh_root: Path, session_records: list
) -> None:
    write_session(dsh_root, session_records)
    result = runner.invoke(
        debrief_app,
        ["--export", "pptx", "--no-capture", "--out", str(tmp_path / "d")],
    )
    assert result.exit_code == 2
    assert "PPTX export has no pathway" in result.stdout


def test_pdf_export_without_browser_exits_1(
    tmp_path: Path, dsh_root: Path, session_records: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_session(dsh_root, session_records)
    monkeypatch.setattr("navig_debrief.commands.debrief.service.shots_available", lambda: False)
    result = runner.invoke(
        debrief_app, ["--export", "pdf", "--out", str(tmp_path / "d")]
    )
    assert result.exit_code == 1
    assert "no Edge/Chrome" in result.stdout


def test_technical_on_a_plan_warns_but_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from navig_debrief.presentation import plan_skeleton

    monkeypatch.setattr(
        "navig_debrief.narrate.author_plan", lambda prompt: plan_skeleton(prompt)
    )
    result = runner.invoke(
        debrief_app,
        ["--plan", "thing", "--technical", "--out", str(tmp_path / "d")],
    )
    assert result.exit_code == 0, result.stdout
    assert "nothing to show on a proposal" in result.stdout


def test_help_lists_the_new_surface() -> None:
    result = runner.invoke(debrief_app, ["--help"])
    assert result.exit_code == 0
    for needle in ("--plan", "--session", "--export", "--technical", "--profile"):
        assert needle in result.stdout
    # The report workflow keeps its verbs.
    for verb in ("build", "list", "open", "shot"):
        assert verb in result.stdout
