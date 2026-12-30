"""style diff / export / render: the catalogue's two copies stop reverting each other, and a template renders."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_generate import style_catalog
from navig_generate.commands import generate as gen_cmd
from navig_generate.commands.generate import generate_app

RUN = CliRunner()


def _catalog(**overrides: dict) -> dict:
    data = json.loads(style_catalog.BUNDLED.read_text(encoding="utf-8"))
    for sid, fields in overrides.items():
        style = style_catalog.find(data, sid)
        assert style is not None, sid
        style.update(fields)
    return data


def _first(kind: str) -> dict:
    return next(s for s in style_catalog.load()["styles"] if s.get("kind") == kind)


# ── diff ────────────────────────────────────────────────────────────────────

def test_diff_of_a_catalogue_with_itself_is_in_sync() -> None:
    data = style_catalog.load()
    assert style_catalog.in_sync(style_catalog.diff(data, json.loads(json.dumps(data))))


def test_diff_names_the_field_and_ignores_formatting(tmp_path: Path) -> None:
    sid = _first("image")["id"]
    theirs = _catalog(**{sid: {"motion": "something older"}})
    report = style_catalog.diff(style_catalog.load(), theirs)
    assert [(r[0], r[1]) for r in report["fields"]] == [(sid, "motion")]
    assert report["fields"][0][3] == "something older"
    # The same values in another layout are not a difference.
    reformatted = json.loads(json.dumps(style_catalog.load(), indent=4, ensure_ascii=True))
    assert style_catalog.in_sync(style_catalog.diff(style_catalog.load(), reformatted))


def test_diff_reports_ids_on_one_side_only() -> None:
    theirs = style_catalog.load()
    dropped = theirs["styles"].pop()["id"]
    theirs["styles"].append({"id": "ZZZ-99", "kind": "image", "title": "new"})
    report = style_catalog.diff(style_catalog.load(), theirs)
    assert report["only_ours"] == [dropped]
    assert report["only_theirs"] == ["ZZZ-99"]


def test_cli_diff_exit_codes(tmp_path: Path) -> None:
    same = tmp_path / "same.json"
    same.write_bytes(style_catalog.BUNDLED.read_bytes())
    assert RUN.invoke(generate_app, ["style", "diff", str(same)]).exit_code == 0

    sid = _first("image")["id"]
    drift = tmp_path / "drift.json"
    drift.write_text(json.dumps(_catalog(**{sid: {"prompt": "older prompt, no text."}})), encoding="utf-8")
    res = RUN.invoke(generate_app, ["style", "diff", str(drift)])
    assert res.exit_code == 1, res.output
    assert f"{sid}.prompt" in res.output

    js = RUN.invoke(generate_app, ["style", "diff", str(drift), "--json"])
    payload = json.loads(js.output)
    assert js.exit_code == 1 and payload["in_sync"] is False
    assert payload["fields"][0][:2] == [sid, "prompt"]

    assert RUN.invoke(generate_app, ["style", "diff", str(tmp_path / "missing.json")]).exit_code == 2


def test_diff_output_windows_on_where_a_long_value_changes() -> None:
    head = "x" * 300
    ours, theirs = gen_cmd._clip_pair(head + " new ending", head + " old ending")
    assert ours != theirs
    assert "new ending" in ours and "old ending" in theirs
    assert ours.startswith("…")
    assert gen_cmd._clip_pair(None, "abc") == ("—", "abc")


def test_cli_diff_defaults_to_the_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "styles.json").write_bytes(style_catalog.BUNDLED.read_bytes())
    monkeypatch.setenv("NAVIG_WORKSPACE", str(tmp_path))
    res = RUN.invoke(generate_app, ["style", "diff"])
    assert res.exit_code == 0, res.output


# ── export ──────────────────────────────────────────────────────────────────

def test_export_writes_bytes_and_keeps_the_previous_copy(tmp_path: Path) -> None:
    dest = tmp_path / "styles.json"
    dest.write_text('{"schema": "old", "styles": []}', encoding="utf-8")
    res = RUN.invoke(generate_app, ["style", "export", str(dest)])
    assert res.exit_code == 0, res.output
    assert dest.read_bytes() == style_catalog.BUNDLED.read_bytes()
    backups = list(tmp_path.glob("styles.json.bak-*"))
    assert len(backups) == 1 and '"old"' in backups[0].read_text(encoding="utf-8")
    # Round trip: an exported copy diffs clean, and a second export is a no-op.
    assert RUN.invoke(generate_app, ["style", "diff", str(dest)]).exit_code == 0
    again = RUN.invoke(generate_app, ["style", "export", str(dest)])
    assert again.exit_code == 0 and "already matches" in again.output
    assert len(list(tmp_path.glob("styles.json.bak-*"))) == 1


def test_export_refuses_a_missing_directory(tmp_path: Path) -> None:
    res = RUN.invoke(generate_app, ["style", "export", str(tmp_path / "nope" / "styles.json")])
    assert res.exit_code == 2


# ── render ──────────────────────────────────────────────────────────────────

def test_compose_prompt_adds_subject_and_the_no_text_law() -> None:
    style = _first("image")
    prompt = style_catalog.compose_prompt(style, "a rooftop at dawn.")
    assert prompt.startswith("Subject: a rooftop at dawn. ")
    assert style["prompt"].strip() in prompt
    assert prompt.endswith(style_catalog.NO_TEXT_LAW)
    assert "#" not in style_catalog.NO_TEXT_LAW  # a hex code gets rendered as a caption


@pytest.mark.parametrize("kind", ["layout", "archive"])
def test_compose_prompt_refuses_type_set_by_us(kind: str) -> None:
    with pytest.raises(ValueError, match=kind):
        style_catalog.compose_prompt({"id": "X-1", "kind": kind, "prompt": "anything"})


def test_cli_render_dry_run_prints_the_prompt_and_generates_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(gen_cmd, "media_gen", lambda **kw: calls.append(kw))
    style = _first("image")
    res = RUN.invoke(generate_app, ["style", "render", style["id"].lower(), "--dry-run"])
    assert res.exit_code == 0, res.output
    assert style_catalog.NO_TEXT_LAW in res.output
    assert calls == []


def test_cli_render_hands_the_composed_prompt_to_gen(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(gen_cmd, "media_gen", lambda **kw: calls.append(kw))
    style = _first("image")
    res = RUN.invoke(generate_app, ["style", "render", style["id"], "--n", "2", "--size", "1024x1536"])
    assert res.exit_code == 0, res.output
    assert len(calls) == 1
    assert calls[0]["prompt"] == style_catalog.compose_prompt(style)
    assert (calls[0]["modality"], calls[0]["n"], calls[0]["size"]) == ("image", 2, "1024x1536")


def test_cli_render_refuses_layouts_and_unknown_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gen_cmd, "media_gen", lambda **kw: pytest.fail("must not generate"))
    assert RUN.invoke(generate_app, ["style", "render", _first("layout")["id"]]).exit_code == 1
    assert RUN.invoke(generate_app, ["style", "render", "NOPE-00"]).exit_code == 1


def test_show_prints_brackets_literally(monkeypatch: pytest.MonkeyPatch) -> None:
    data = style_catalog.load()
    style = data["styles"][0]
    style["prompt"] = "a [bold]bracketed[/bold] prompt, no text."
    monkeypatch.setattr(gen_cmd, "_load_styles", lambda: data)
    res = RUN.invoke(generate_app, ["style", "show", style["id"]])
    assert "[bold]bracketed[/bold]" in res.output
