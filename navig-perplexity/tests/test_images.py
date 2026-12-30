"""The `image` command: a usable generation prompt, and the file copied out."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_perplexity import engine, images
from navig_perplexity.commands import perplexity as cli

from fake_driver import FakeDriver

runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    FakeDriver.instances = []
    FakeDriver.fail_at = None
    FakeDriver.answer_text = ""
    FakeDriver.sources = []
    FakeDriver.media_urls = []
    FakeDriver.sidebar_titles = []
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_SESSION_ID", "session-test")
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    monkeypatch.setattr(engine, "Driver", FakeDriver)
    monkeypatch.setattr(cli, "Driver", FakeDriver)
    return tmp_path


# ── prompt composition ─────────────────────────────────────────────────


def test_the_prompt_is_self_contained_and_asks_for_one_image():
    prompt = images.ImageRequest(subject="a red panda asleep on a branch", aspect="16:9",
                                 style="dark-premium").prompt()
    assert "a red panda asleep on a branch" in prompt
    assert "16:9" in prompt
    assert "dark premium" in prompt
    assert "ONE image" in prompt
    assert "no watermark" in prompt


def test_an_unknown_style_is_passed_through_as_a_description():
    prompt = images.ImageRequest(subject="x", style="grainy 90s VHS still").prompt()
    assert "grainy 90s VHS still" in prompt


def test_text_is_rendered_only_when_asked():
    with_text = images.ImageRequest(subject="poster", text="Every change, explained").prompt()
    assert 'render ONLY the exact text "Every change, explained"' in with_text
    without = images.ImageRequest(subject="poster").prompt()
    assert "no lettering" in without
    assert "render ONLY the exact text" not in without


def test_an_empty_subject_is_a_usage_error():
    with pytest.raises(images.ImagePromptError) as excinfo:
        images.ImageRequest(subject="   ").prompt()
    assert "describe the image" in str(excinfo.value)


def test_an_unknown_aspect_falls_back_to_wide():
    prompt = images.ImageRequest(subject="x", aspect="banana").prompt()
    assert "16:9" in prompt


def test_slug_is_alias_safe():
    assert images.slug("NAVIG Recall — hero!") == "navig-recall-hero"
    assert images.slug("   ") == "image"


def test_media_first_reports_what_is_missing():
    assert images.media_first({"media": ["/tmp/a.png"]}) == "/tmp/a.png"
    with pytest.raises(images.ImagePromptError) as generated:
        images.media_first({"images": ["https://x/y.png"]})
    assert "not saved locally" in str(generated.value)
    with pytest.raises(images.ImagePromptError) as nothing:
        images.media_first({})
    assert "without an image" in str(nothing.value)


# ── the command ────────────────────────────────────────────────────────


def _fake_media(monkeypatch, tmp_path):
    """Make --media write a real PNG-ish file instead of downloading one."""

    def fake_download(urls, reg, alias):
        folder = tmp_path / "media" / alias
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / "01.png"
        target.write_bytes(b"\x89PNG generated")
        reg.add_artifact(alias, str(target), kind="image")
        return [str(target)]

    monkeypatch.setattr(engine, "_download_media", fake_download)


def test_image_generates_and_copies_the_file(monkeypatch, tmp_path):
    _fake_media(monkeypatch, tmp_path)
    target = tmp_path / "hero.png"
    result = runner.invoke(cli.app, ["image", "a red panda", "--out", str(target), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["success"] is True
    assert payload["media"]
    assert target.read_bytes() == b"\x89PNG generated"
    assert payload["output_path"] == str(target)


def test_image_refuses_to_clobber_the_out_file(monkeypatch, tmp_path):
    _fake_media(monkeypatch, tmp_path)
    target = tmp_path / "hero.png"
    target.write_text("keep me", encoding="utf-8")
    result = runner.invoke(cli.app, ["image", "a red panda", "--out", str(target)])
    assert result.exit_code == 1
    assert "already" in result.output and "force" in result.output
    assert target.read_text(encoding="utf-8") == "keep me"


def test_image_without_a_generated_file_fails_honestly(monkeypatch):
    monkeypatch.setattr(engine, "_download_media", lambda urls, reg, alias: [])
    result = runner.invoke(cli.app, ["image", "a red panda"])
    assert result.exit_code == 1
    assert "without an image" in result.output


def test_the_image_conversation_is_persistent_by_default(monkeypatch, tmp_path):
    _fake_media(monkeypatch, tmp_path)
    payload = json.loads(
        runner.invoke(cli.app, ["image", "a red panda", "--json"]).output
    )
    assert payload["lifecycle"] == "persistent"
