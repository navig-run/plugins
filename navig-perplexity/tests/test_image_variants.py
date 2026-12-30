"""Image variants and reference-based edits: prompts, outputs, attachments."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_perplexity import engine, images
from navig_perplexity.commands import perplexity as cli

runner = CliRunner()


class FakeRegistry:
    def add_artifact(self, alias, path, kind="image"):
        self.alias = alias

    def get(self, alias):
        return type("Row", (), {"as_dict": lambda self: {"artifacts": []}})()


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    calls: list[dict] = []
    media = []
    for index in range(1, 4):
        path = tmp_path / f"media-{index}.png"
        path.write_bytes(b"\x89PNG fake")
        media.append(str(path))

    def fake_delegate(prompt, **kwargs):
        calls.append({"prompt": prompt, **kwargs})
        item = media[(len(calls) - 1) % len(media)]
        return {"success": True, "content": "image", "media": [item], "images": [],
                "thread_alias": "image-test", "sources": []}

    def fake_write_output(path, content, *, force=False):
        if Path(path).exists() and not force:
            raise engine.DelegationError("exists", "pass --force")
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text("", encoding="utf-8")
        return str(Path(path).resolve())

    monkeypatch.setattr(cli, "_delegate", fake_delegate)
    monkeypatch.setattr(images, "media_first", lambda result: result["media"][0])
    monkeypatch.setattr(engine, "_write_output", fake_write_output)
    monkeypatch.setattr(cli, "Registry", FakeRegistry)
    return {"calls": calls, "tmp": tmp_path}


def test_two_variants_are_two_generations_with_a_variation_prompt(isolated):
    result = runner.invoke(cli.app, ["image", "a lamp", "--variants", "2", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["variants"] == 2
    calls = isolated["calls"]
    assert len(calls) == 2
    assert "variation #2" in calls[1]["prompt"]
    assert calls[1]["continue_"] is None            # each variation is its own conversation
    assert calls[1]["new"] is True
    assert calls[1]["topic"].endswith("-v2")


def test_variant_outputs_get_numbered_names(isolated):
    target = isolated["tmp"] / "hero.png"
    result = runner.invoke(cli.app, ["image", "a lamp", "--variants", "2", "--out", str(target),
                                     "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert len(payload["outputs"]) == 2
    assert payload["outputs"][0].endswith("hero-v1.png")
    assert payload["outputs"][1].endswith("hero-v2.png")
    assert Path(payload["outputs"][0]).read_bytes() == b"\x89PNG fake"


def test_a_reference_image_is_attached_and_named_in_the_prompt(isolated):
    reference = isolated["tmp"] / "poster.png"
    reference.write_bytes(b"\x89PNG ref")
    result = runner.invoke(cli.app, ["image", "make it night, neon", "--reference", str(reference),
                                     "--out", str(isolated["tmp"] / "night.png"), "--json"])
    assert result.exit_code == 0, result.output
    call = isolated["calls"][0]
    assert call["attach"] == (str(reference),)
    assert "visual reference" in call["prompt"]
    assert "make it night, neon" in call["prompt"]


def test_a_missing_reference_is_actionable(isolated):
    result = runner.invoke(cli.app, ["image", "x", "--reference", str(isolated["tmp"] / "nope.png")])
    assert result.exit_code == 1
    assert "reference not found" in result.output
