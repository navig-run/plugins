"""Gemini honours the requested framing, and can edit an image.

Two defects pinned here:
- `--size 1024x1536` never reached Gemini, so a portrait request came back as a wide frame;
- `navig generate edit` could only call OpenAI, so a character's poses could not be painted
  from its master once that account ran dry.
"""

from __future__ import annotations

import asyncio
import base64

import pytest

from navig_generate.tools import image_generation as ig
from navig_generate.tools.image_generation import (
    GEMINI_ASPECTS,
    ImageGenerationConfig,
    ImageGenerator,
    ImageProvider,
    nearest_gemini_aspect,
)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("1024x1536", "2:3"),  # the portrait a sprite sheet needs
        ("1536x1024", "3:2"),
        ("1024x1024", "1:1"),
        ("1080x1920", "9:16"),  # vertical video
        ("1920x1080", "16:9"),
        ("2048x1024", "16:9"),  # 2:1 has no exact ratio: the nearest wide one
        ("garbage", "1:1"),  # unparseable -> square, never an exception
        ("1024x0", "1:1"),
    ],
)
def test_nearest_gemini_aspect(requested: str, expected: str) -> None:
    assert nearest_gemini_aspect(requested) == expected


def test_every_result_is_a_ratio_gemini_accepts() -> None:
    for requested in ("640x480", "300x1000", "5000x1000", "1x1"):
        assert nearest_gemini_aspect(requested) in GEMINI_ASPECTS


class _Response:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _Client:
    """Records the one POST and answers with a single inline image."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def post(self, url: str, headers: dict, json: dict) -> _Response:  # noqa: A002
        self.calls.append({"url": url, "json": json})
        image = base64.b64encode(b"png-bytes").decode("ascii")
        return _Response(
            {"candidates": [{"content": {"parts": [{"inlineData": {"data": image}}]}}]}
        )


def _generator(monkeypatch: pytest.MonkeyPatch) -> tuple[ImageGenerator, _Client]:
    gen = ImageGenerator(
        ImageGenerationConfig(gemini_api_key="test-key", save_locally=False)
    )
    client = _Client()

    async def get_client() -> _Client:
        return client

    monkeypatch.setattr(gen, "_get_client", get_client)
    return gen, client


def test_generate_sends_the_aspect_ratio(monkeypatch: pytest.MonkeyPatch) -> None:
    gen, client = _generator(monkeypatch)
    images = asyncio.run(
        gen._generate_gemini("a pigeon", ImageProvider.GEMINI_PRO, 1, size="1024x1536")
    )
    config = client.calls[0]["json"]["generationConfig"]
    assert config["imageConfig"] == {"aspectRatio": "2:3"}
    assert images[0].size == "1024x1536"


def test_generate_without_size_leaves_the_framing_to_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gen, client = _generator(monkeypatch)
    asyncio.run(gen._generate_gemini("a pigeon", ImageProvider.GEMINI_FLASH, 1))
    assert "imageConfig" not in client.calls[0]["json"]["generationConfig"]


def test_gemini_edit_sends_the_source_and_keeps_its_aspect(
    monkeypatch, tmp_path
) -> None:
    source = tmp_path / "master.png"
    source.write_bytes(b"fake")
    monkeypatch.setattr(ig, "_image_size", lambda path: "1024x1536")
    gen, client = _generator(monkeypatch)

    image = asyncio.run(
        gen.edit(str(source), "she coughs", provider=ImageProvider.GEMINI_PRO)
    )

    body = client.calls[0]["json"]
    parts = body["contents"][0]["parts"]
    assert parts[0] == {"text": "she coughs"}
    assert parts[1]["inlineData"]["data"] == base64.b64encode(b"fake").decode("ascii")
    assert body["generationConfig"]["imageConfig"] == {"aspectRatio": "2:3"}
    assert "gemini-3-pro-image" in client.calls[0]["url"]
    assert image.provider is ImageProvider.GEMINI_PRO


def test_gemini_edit_refuses_a_mask(monkeypatch, tmp_path) -> None:
    gen, _ = _generator(monkeypatch)
    with pytest.raises(ValueError, match="mask"):
        asyncio.run(
            gen.edit(
                str(tmp_path / "a.png"),
                "x",
                mask_path="m.png",
                provider=ImageProvider.GEMINI_PRO,
            )
        )


def test_edit_refuses_a_provider_that_cannot_edit(monkeypatch, tmp_path) -> None:
    gen, _ = _generator(monkeypatch)
    with pytest.raises(ValueError, match="edit supports"):
        asyncio.run(
            gen.edit(str(tmp_path / "a.png"), "x", provider=ImageProvider.RECRAFT)
        )
