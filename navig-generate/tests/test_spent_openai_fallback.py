"""A spent OpenAI image account falls through to Gemini Pro — only for the default.

Measured 2026-12-05: every render answered HTTP 429 "You have no credits
remaining" while a Gemini key sat unused. An explicit --provider is never
swapped behind the operator's back; a rate limit or a refused model is not a
spent account.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from navig_generate.tools.image_generation import (
    GeneratedImage,
    ImageGenerationConfig,
    ImageGenerator,
    ImageProvider,
    ImageSize,
    _is_spent,
)


def _status_error(status: int, message: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.openai.com/v1/images/generations")
    return httpx.HTTPStatusError(
        message, request=request, response=httpx.Response(status, request=request)
    )


SPENT = _status_error(
    429,
    "HTTP 429: You have no credits remaining. Add credits to continue using the API.",
)
RATE = _status_error(429, "HTTP 429: Rate limit reached for requests per minute.")


def _gen(monkeypatch, *, default=ImageProvider.OPENAI_GPT_IMAGE, gemini_key="g-key"):
    gen = ImageGenerator(
        ImageGenerationConfig(
            provider=default,
            openai_api_key="o-key",
            gemini_api_key=gemini_key,
            save_locally=False,
        )
    )
    calls: list[str] = []

    async def openai(*_a, **_k):
        calls.append("openai")
        raise SPENT

    async def gemini(prompt, provider, n, reference_images=None, size=None):
        calls.append(f"gemini:{provider.value}:{size}")
        return [
            GeneratedImage(
                prompt=prompt,
                revised_prompt=None,
                provider=provider,
                size=size or "",
                b64_data="eA==",
                generation_time=0.0,
                model="m",
            )
        ]

    monkeypatch.setattr(gen, "_generate_openai_gpt_image", openai)
    monkeypatch.setattr(gen, "_generate_gemini", gemini)
    return gen, calls


def test_the_default_falls_through_to_gemini_when_openai_is_spent(monkeypatch):
    gen, calls = _gen(monkeypatch)
    images = asyncio.run(
        gen.generate("a pigeon", size=ImageSize.PORTRAIT_GPT, save=False)
    )
    assert calls == ["openai", "gemini:gemini_pro:1024x1536"]
    assert images[0].provider is ImageProvider.GEMINI_PRO


def test_an_explicit_openai_choice_is_never_swapped(monkeypatch):
    gen, calls = _gen(monkeypatch)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(
            gen.generate(
                "a pigeon", provider=ImageProvider.OPENAI_GPT_IMAGE, save=False
            )
        )
    assert calls == ["openai"]


def test_no_gemini_key_means_the_real_error(monkeypatch):
    # No other account may hold a key either, or the chain would (rightly) use it.
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "RECRAFT_API_KEY", "STABILITY_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    gen, calls = _gen(monkeypatch, gemini_key=None)
    with pytest.raises(httpx.HTTPStatusError, match="no credits"):
        asyncio.run(gen.generate("a pigeon", save=False))
    assert calls == ["openai"]


def test_a_rate_limit_is_not_a_spent_account(monkeypatch):
    gen, _ = _gen(monkeypatch)
    assert gen._can_fall_to_gemini(RATE) is False
    assert gen._can_fall_to_gemini(SPENT) is True


def test_edit_follows_a_gemini_default(monkeypatch, tmp_path):
    gen, calls = _gen(monkeypatch, default=ImageProvider.GEMINI_PRO)
    monkeypatch.setattr(
        "navig_generate.tools.image_generation._image_size", lambda _p: "848x1264"
    )
    src = tmp_path / "a.png"
    src.write_bytes(b"x")
    image = asyncio.run(gen.edit(str(src), "she coughs"))
    assert calls == ["gemini:gemini_pro:848x1264"]
    assert image.provider is ImageProvider.GEMINI_PRO


def test_a_mask_still_goes_to_openai_under_a_gemini_default(monkeypatch, tmp_path):
    gen, calls = _gen(monkeypatch, default=ImageProvider.GEMINI_PRO)
    gen.config.openai_api_key = None
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="OpenAI API key"):
        asyncio.run(
            gen.edit(str(tmp_path / "a.png"), "x", mask_path=str(tmp_path / "m.png"))
        )
    assert calls == []


# ── any spent default, not only OpenAI (measured 2026-12-15) ────────────────
# The default gemini_pro answered 402 and openai 429 "no credits" while a recraft
# key sat unused: every plain `navig generate gen` failed.

GEMINI_402 = httpx.HTTPStatusError(
    "Client error '402 Payment Required'",
    request=httpx.Request("POST", "https://generativelanguage.googleapis.com/x"),
    response=httpx.Response(402, request=httpx.Request("POST", "https://g/x")),
)


def _chain(monkeypatch, *, gemini=GEMINI_402, openai=SPENT, recraft=None, recraft_key="r-key"):
    """A gemini_pro default whose providers answer as given (an exception, or None = renders)."""
    for name in ("RECRAFT_API_KEY", "STABILITY_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    gen = ImageGenerator(ImageGenerationConfig(
        provider=ImageProvider.GEMINI_PRO, openai_api_key="o-key", gemini_api_key="g-key",
        recraft_api_key=recraft_key, save_locally=False,
    ))
    calls: list[str] = []

    def fake(name, outcome, provider):
        async def run(*_a, **_k):
            calls.append(name)
            if outcome is not None:
                raise outcome
            return [GeneratedImage(prompt="p", revised_prompt=None, provider=provider, size="",
                                   b64_data="eA==", generation_time=0.0, model="m")]
        return run

    monkeypatch.setattr(gen, "_generate_gemini", fake("gemini", gemini, ImageProvider.GEMINI_PRO))
    monkeypatch.setattr(gen, "_generate_openai_gpt_image",
                        fake("openai", openai, ImageProvider.OPENAI_GPT_IMAGE))
    monkeypatch.setattr(gen, "_generate_recraft", fake("recraft", recraft, ImageProvider.RECRAFT))
    return gen, calls


def test_a_spent_gemini_default_falls_past_a_spent_openai_to_recraft(monkeypatch):
    gen, calls = _chain(monkeypatch)
    images = asyncio.run(gen.generate("a coastline", save=False))
    assert calls == ["gemini", "openai", "recraft"]
    assert images[0].provider is ImageProvider.RECRAFT


def test_a_spent_gemini_default_takes_the_next_account_that_works(monkeypatch):
    gen, calls = _chain(monkeypatch, openai=None)
    images = asyncio.run(gen.generate("a coastline", save=False))
    assert calls == ["gemini", "openai"]
    assert images[0].provider is ImageProvider.OPENAI_GPT_IMAGE


def test_every_account_spent_raises_the_first_error(monkeypatch):
    gen, calls = _chain(monkeypatch, recraft=SPENT)
    with pytest.raises(httpx.HTTPStatusError, match="402"):
        asyncio.run(gen.generate("a coastline", save=False))
    assert calls == ["gemini", "openai", "recraft"]


def test_an_account_without_a_key_is_skipped(monkeypatch):
    gen, calls = _chain(monkeypatch, recraft_key=None)
    with pytest.raises(httpx.HTTPStatusError, match="402"):
        asyncio.run(gen.generate("a coastline", save=False))
    assert calls == ["gemini", "openai"]


def test_an_explicit_gemini_choice_is_never_swapped(monkeypatch):
    gen, calls = _chain(monkeypatch)
    with pytest.raises(httpx.HTTPStatusError, match="402"):
        asyncio.run(gen.generate("a coastline", provider=ImageProvider.GEMINI_PRO, save=False))
    assert calls == ["gemini"]


def test_a_real_error_mid_chain_is_raised_not_skipped(monkeypatch):
    gen, calls = _chain(monkeypatch, openai=ValueError("bad prompt"))
    with pytest.raises(ValueError, match="bad prompt"):
        asyncio.run(gen.generate("a coastline", save=False))
    assert calls == ["gemini", "openai"]


def test_a_rate_limited_default_does_not_fall_through(monkeypatch):
    gen, calls = _chain(monkeypatch, gemini=RATE)
    with pytest.raises(httpx.HTTPStatusError, match="Rate limit"):
        asyncio.run(gen.generate("a coastline", save=False))
    assert calls == ["gemini"]


def test_references_never_fall_to_a_provider_that_drops_them(monkeypatch, tmp_path):
    gen, calls = _chain(monkeypatch)
    ref = tmp_path / "ref.png"
    ref.write_bytes(b"x")
    with pytest.raises(httpx.HTTPStatusError, match="402"):
        asyncio.run(gen.generate("a coastline", reference_images=[str(ref)], save=False))
    assert calls == ["gemini"]  # openai and recraft cannot take a reference image


def test_each_warning_names_the_account_that_owns_its_error(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr("navig_generate.tools.image_generation.logger.warning",
                        lambda msg, *args: seen.append(msg % args))
    gen, _ = _chain(monkeypatch)
    asyncio.run(gen.generate("a coastline", save=False))
    assert len(seen) == 2
    assert seen[0].startswith("google") and "402" in seen[0] and "openai_gpt_image" in seen[0]
    assert seen[1].startswith("openai") and "no credits" in seen[1] and "recraft" in seen[1]


def test_a_default_variant_records_who_actually_rendered_it():
    from navig_generate.media.generation_service import _rendered_by

    img = GeneratedImage(prompt="p", revised_prompt=None, provider=ImageProvider.RECRAFT,
                         size="", b64_data="eA==", generation_time=0.0, model="m")
    assert _rendered_by(img) == "recraft"

    class _Plain:
        provider = "kling"

    assert _rendered_by(_Plain()) == "kling"
    assert _rendered_by(object()) == ""


def test_a_429_body_naming_credit_marks_the_account_spent():
    """``raise_for_status()`` keeps the provider's words out of the exception text."""
    request = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta")

    def error(body: dict) -> httpx.HTTPStatusError:
        response = httpx.Response(429, json=body, request=request)
        with pytest.raises(httpx.HTTPStatusError) as caught:
            response.raise_for_status()
        return caught.value

    assert _is_spent(error({"error": {"message": "You exceeded your current quota."}}))
    assert _is_spent(error({"code": "not_enough_credits", "message": "Not enough credits"}))
    assert not _is_spent(error({"error": {"message": "Rate limit reached."}}))
