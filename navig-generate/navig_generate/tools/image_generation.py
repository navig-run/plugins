"""
NAVIG Image Generation Tool

AI-powered image generation using:
- OpenAI DALL-E 3
- Stability AI (Stable Diffusion)
- Local models (via ComfyUI/Automatic1111)
- ElevenLabs Flows (gpt-image / gemini image / seedream — one ElevenLabs
  subscription; Pro plan or above, submit → poll → signed URL)
- FLUX Kontext on Replicate (instruction edits that keep the subject)

Features:
- Multiple provider support
- Image editing and variations
- Prompt enhancement
- Output management
"""

from __future__ import annotations

import asyncio
import base64
import math
import mimetypes
import os
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from navig_sdk.host import media_dir

if TYPE_CHECKING:
    import httpx

try:
    import httpx

    HTTPX_AVAILABLE = True
except ImportError:
    httpx = None  # type: ignore[assignment]
    HTTPX_AVAILABLE = False

from navig_generate._compat import get_logger

logger = get_logger("tools.image_generation")


def _image_check(resp: Any, what: str) -> None:
    """Raise with the provider's OWN message, not just a status code.

    The failure that matters most here is 402 `paid_plan_required` (ElevenLabs
    Flows under a creator plan), whose BODY names the plan you need — a bare
    ``raise_for_status()`` would report "Client error '402 Payment Required'"
    and leave the user guessing what to do.
    """
    if resp.status_code < 400:
        return
    detail: Any = None
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            detail = payload.get("detail") or payload.get("title") or payload
        else:
            detail = payload
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("status") or detail
    except Exception:  # noqa: BLE001 — a non-JSON error body is still worth reporting
        detail = (resp.text or "").strip()[:300] or None
    raise RuntimeError(f"{what} failed ({resp.status_code}): {detail or 'no detail returned'}")


def eleven_aspect_and_resolution(size: ImageSize) -> tuple[str, str]:
    """Map an ``ImageSize`` onto the two enums Flows actually accepts.

    Flows does not take ``1024x1536`` — it takes ``aspect_ratio`` (``2:3`` …)
    plus ``resolution`` (``1K``/``2K``/``4K``). The size is matched to the
    nearest allowed ratio in log space, so 1792x1024 lands on 16:9 instead of
    drifting onto a ratio the request would reject or silently reframe.

    The resolution bucket keys off the LONG edge: a portrait 1024x1792 asked
    for 1K would come back ~1024 tall — smaller than the size the caller
    requested — so anything over 1024 on either axis goes to 2K.
    """
    width, height = (int(x) for x in size.value.lower().split("x"))
    allowed = ((1, 1), (2, 3), (3, 2), (3, 4), (4, 3), (4, 5), (5, 4), (9, 16), (16, 9), (21, 9))
    target = width / height
    num, den = min(allowed, key=lambda r: abs(math.log((r[0] / r[1]) / target)))
    long_edge = max(width, height)
    resolution = "1K" if long_edge <= 1024 else ("2K" if long_edge <= 2048 else "4K")
    return f"{num}:{den}", resolution


def eleven_image_body(
    model: str, prompt: str, size: ImageSize, seed: int | None = None
) -> dict[str, Any]:
    """The Flows image request for ``model``.

    Flows rejects a field the selected model does not list, so each output
    control is sent only to the models that take it.
    """
    aspect_ratio, resolution = eleven_aspect_and_resolution(size)
    body: dict[str, Any] = {"model_id": model, "prompt": prompt, "aspect_ratio": aspect_ratio}
    if model != "gemini-2.5-flash-image":
        body["resolution"] = resolution
    if model.startswith("gpt-image-"):
        # 2.5 defaults to "high"; keep the price the earlier default model had.
        body["quality"] = "medium"
    if seed is not None and model.startswith("bytedance-seedream-"):
        body["seed"] = seed
    return body


class ImageProvider(Enum):
    """Supported image generation providers."""

    OPENAI = "openai"  # DALL-E 3
    OPENAI_GPT_IMAGE = "openai_gpt_image"  # gpt-image (generate + edit, b64)
    RECRAFT = "recraft"  # Recraft V3 — raster + vector
    GEMINI_FLASH = "gemini_flash"  # Google gemini-2.5-flash-image
    GEMINI_PRO = "gemini_pro"  # Google gemini-3-pro-image
    STABILITY = "stability"  # Stability AI
    LOCAL = "local"  # Local model (ComfyUI, A1111)
    # ElevenLabs Flows image — rides the ElevenLabs subscription. Reachable by an
    # explicit `--provider elevenlabs` / IMAGE_PROVIDER, never by the smart default
    # below: its endpoints answer 402 `paid_plan_required` under a creator plan
    # (measured 2026-10-14), and a key held only for audio must not hijack the
    # image default into a dead end.
    ELEVENLABS = "elevenlabs"
    # FLUX Kontext on Replicate: an instruction edit that keeps the subject (face,
    # outfit, framing), and plain text-to-image without an input. Explicit only —
    # a Replicate token held for video must not take over the image default.
    KONTEXT = "kontext"


#: The billing account behind each provider: one spent account takes all its models with it.
_ACCOUNT = {
    ImageProvider.OPENAI: "openai",
    ImageProvider.OPENAI_GPT_IMAGE: "openai",
    ImageProvider.GEMINI_FLASH: "google",
    ImageProvider.GEMINI_PRO: "google",
    ImageProvider.RECRAFT: "recraft",
    ImageProvider.STABILITY: "stability",
}
#: Where a spent DEFAULT falls through, one provider per account. Never local (needs
#: a server), elevenlabs or kontext (explicit-only, see the enum).
_SPENT_FALLBACK = (ImageProvider.GEMINI_PRO, ImageProvider.OPENAI_GPT_IMAGE,
                   ImageProvider.RECRAFT, ImageProvider.STABILITY)
_TAKES_REFERENCES = (ImageProvider.GEMINI_FLASH, ImageProvider.GEMINI_PRO, ImageProvider.KONTEXT)


def _is_spent(exc: Exception) -> bool:
    """An account that cannot pay for this render: 402, or a 429 that names credit,
    quota or billing. A plain rate limit, a bad prompt or a refused model is not."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 402:
        return True
    text = f"{exc} {_error_detail(exc)}".lower()
    return status == 429 and any(k in text for k in ("credit", "quota", "billing"))


def _error_detail(exc: Exception) -> str:
    """The provider's own words: ``raise_for_status()`` leaves them out of the exception."""
    response = getattr(exc, "response", None)
    if response is None:
        return ""
    try:
        payload = response.json()
        error = payload.get("error") or payload
        if isinstance(error, dict):
            return " ".join(str(error.get(k) or "") for k in ("message", "code", "status", "type"))
        return str(error)
    except Exception:  # noqa: BLE001 — not JSON (or not read): use the raw body, if any
        return str(getattr(response, "text", "") or "")[:500]


# Which ImageProvider a bare vault/media key label maps to (for the smart default).
#
# NOTE "openai" → OPENAI_GPT_IMAGE, not OPENAI: OPENAI is the DALL-E 3 path, and
# OpenAI has retired that model — a current project-scoped key (sk-proj-...) gets
# `400 The model 'dall-e-3' does not exist`, which reads like a broken key rather
# than a stale model id (observed 2026-08-25 on a live key with credit). gpt-image-1
# is its successor and is already fully implemented here as OPENAI_GPT_IMAGE, so a
# freshly configured OpenAI key now works out of the box. The DALL-E path stays
# reachable for anyone whose org still has it: IMAGE_PROVIDER=openai, or
# `navig config set generate.image_provider openai`.
_IMAGE_KEY_TO_PROVIDER: dict[str, ImageProvider] = {
    "openai": ImageProvider.OPENAI_GPT_IMAGE,
    "recraft": ImageProvider.RECRAFT,
    "google": ImageProvider.GEMINI_FLASH,
    "stability": ImageProvider.STABILITY,
}


def _config_get(*dotted_keys: str) -> str | None:
    """Return the first present global-config value among ``dotted_keys``, or
    ``None``. Walks the same ``global_config`` dict that ``navig config get``
    reads, so ``navig config set generate.<key> <value>`` sticks. Never raises."""
    try:
        from navig_generate._compat import global_config

        cfg = global_config()
    except Exception:  # noqa: BLE001 — config is optional; never break generation
        return None
    for dotted in dotted_keys:
        node: Any = cfg
        ok = True
        for part in dotted.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                ok = False
                break
        if ok and node:
            return str(node)
    return None


def _config_image_provider() -> str | None:
    """The persistent default image provider (``generate.image_provider`` →
    ``media.image_provider``), or ``None``."""
    return _config_get("generate.image_provider", "media.image_provider")


def _config_image_quality(fallback: ImageQuality) -> ImageQuality:
    """The persistent default image quality (``generate.default_quality``).

    This is the knob that made ``navig generate`` ignore "make my images
    better": ``ImageGenerator.generate`` has always accepted ``quality``, but the
    CLI path never set it, so every run silently used ``standard`` (= OpenAI
    ``medium``). ``navig config set generate.default_quality high`` now reaches
    the request. An unknown value falls back to the built-in default rather than
    failing a generation over a typo.
    """
    raw = (_config_get("generate.default_quality") or "").strip().lower()
    if not raw:
        return fallback
    try:
        return ImageQuality(raw)
    except ValueError:
        logger.warning(
            "Ignoring invalid generate.default_quality %r — valid options: %s",
            raw, ", ".join(q.value for q in ImageQuality),
        )
        return fallback


def _config_image_size(fallback: ImageSize) -> ImageSize:
    """The persistent default image size (``generate.default_size``), or the
    built-in default when unset/invalid."""
    raw = (_config_get("generate.default_size") or "").strip().lower()
    if not raw:
        return fallback
    try:
        return ImageSize(raw)
    except ValueError:
        logger.warning(
            "Ignoring invalid generate.default_size %r — valid options: %s",
            raw, ", ".join(s.value for s in ImageSize),
        )
        return fallback


def _resolve_default_provider(keys: dict[str, str | None]) -> ImageProvider:
    """Pick the default image provider for ``navig generate``.

    Priority: explicit ``IMAGE_PROVIDER`` env → persistent config
    (``generate.image_provider`` / ``media.image_provider``) → smart default.

    The smart default is the fix for "I configured a Recraft key but it still
    says *OpenAI API key not configured*": if OpenAI (the historical hardcoded
    default) has no key yet exactly one other provider's key IS configured, use
    that provider instead of blindly erroring. Key storage and provider
    selection used to be fully decoupled, so a configured key had no effect.
    """
    explicit = os.environ.get("IMAGE_PROVIDER") or _config_image_provider()
    if explicit:
        try:
            return ImageProvider(str(explicit).strip().lower())
        except ValueError:
            logger.warning(
                "Ignoring invalid image provider %r — valid options: %s",
                explicit, ", ".join(p.value for p in ImageProvider),
            )

    if keys.get("openai"):
        # gpt-image, not the retired DALL-E path (see _IMAGE_KEY_TO_PROVIDER).
        return _IMAGE_KEY_TO_PROVIDER["openai"]
    configured = [p for p in ("recraft", "google", "stability") if keys.get(p)]
    if len(configured) == 1:
        picked = _IMAGE_KEY_TO_PROVIDER[configured[0]]
        logger.info(
            "No OpenAI image key configured — defaulting image generation to %s "
            "(the provider you have a key for). Pin it with "
            "`navig config set generate.image_provider %s`.",
            picked.value, picked.value,
        )
        return picked
    # Nothing (or ambiguously several) configured → keep the historical default;
    # the provider-specific "key not configured" error will guide the user.
    return ImageProvider.OPENAI


# The sizes Recraft's API actually accepts, verified against the live endpoint. The old
# allowlist here was DALL-E's ("1024x1792", "1792x1024"), which Recraft has never
# supported: it answers 400 "Image size is not supported". Worse, anything outside the
# list fell back to 1024x1024 — so a caller asking for a vertical frame silently got a
# SQUARE one, and only found out when the video came back cropped.
RECRAFT_SIZES = (
    "1024x1024", "1365x1024", "1024x1365", "1536x1024", "1024x1536",
    "1820x1024", "1024x1820", "1024x2048", "2048x1024", "1434x1024",
    "1024x1434", "1024x1280", "1280x1024", "1024x1707", "1707x1024",
)


def nearest_recraft_size(requested: str) -> str:
    """The supported Recraft size closest in ASPECT to what was asked for.

    Aspect, not area: the caller cares that a portrait stays a portrait. 1024x1792 (9:15.75)
    maps to 1024x1820, which is 9:16 to three decimal places — exactly what vertical video
    wants, and nothing like the square it used to become.
    """
    if requested in RECRAFT_SIZES:
        return requested
    try:
        width, height = (int(part) for part in requested.lower().split("x", 1))
        wanted = width / height
    except (ValueError, ZeroDivisionError):
        return "1024x1024"
    return min(
        RECRAFT_SIZES,
        key=lambda s: abs((int(s.split("x")[0]) / int(s.split("x")[1])) - wanted),
    )


# Gemini image models take an aspect ratio, not pixel dimensions (generationConfig.imageConfig).
GEMINI_ASPECTS = ("1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9")


def nearest_gemini_aspect(requested: str) -> str:
    """The Gemini aspect ratio closest to a WxH size, so a portrait request stays a portrait.

    Without it every Gemini render came back at the model's own default framing, whatever
    `--size` asked for — a 1024x1536 portrait arrived as a wide 16:9 frame.
    """
    try:
        width, height = (int(part) for part in requested.lower().split("x", 1))
        wanted = width / height
    except (ValueError, ZeroDivisionError):
        return "1:1"
    return min(
        GEMINI_ASPECTS,
        key=lambda a: abs((int(a.split(":")[0]) / int(a.split(":")[1])) - wanted),
    )


def _image_size(path: str) -> str | None:
    """`WxH` of an image file, or None when it cannot be read (the model then picks)."""
    try:
        from PIL import Image  # noqa: PLC0415

        with Image.open(path) as img:
            return f"{img.width}x{img.height}"
    except Exception:  # noqa: BLE001
        return None


class ImageSize(Enum):
    """Standard image sizes."""

    SQUARE_SMALL = "256x256"
    SQUARE_MEDIUM = "512x512"
    SQUARE_LARGE = "1024x1024"
    LANDSCAPE = "1792x1024"
    PORTRAIT = "1024x1792"
    # gpt-image-1's own aspect ratios. The 1792 sizes above are DALL·E 3's, and DALL·E 3
    # is gone from accounts now (see the note at the top of this module) — so the only
    # portrait size the enum offered could not be used by the only model that works, and
    # asking for it returns a 400 that names the MODEL rather than the size.
    PORTRAIT_GPT = "1024x1536"
    LANDSCAPE_GPT = "1536x1024"
    # Recraft's widest supported frame (2:1). The widest the provider can actually
    # render, so an ultrawide wallpaper crops less and enlarges less than 16:9 does.
    WIDE_2K = "2048x1024"


class ImageQuality(Enum):
    """Image quality levels — one scale for every provider.

    ``low | medium | high`` are gpt-image's own vocabulary (so a config value,
    preset or ``--quality`` reads the same as the API); ``standard`` and ``hd``
    are the historical DALL·E-era names kept for compatibility and map to
    medium/high. Each provider translates this one scale in its request builder.
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    STANDARD = "standard"
    HD = "hd"


# Provider vocabularies. gpt-image-1 accepts low|medium|high; DALL·E 3 only
# standard|hd (and dall-e-3 is retired on current accounts), so the coarse scale
# collapses onto its two — sending "high" to DALL·E would be a 400.
_OPENAI_GPT_QUALITY: dict[ImageQuality, str] = {
    ImageQuality.LOW: "low",
    ImageQuality.MEDIUM: "medium",
    ImageQuality.STANDARD: "medium",
    ImageQuality.HIGH: "high",
    ImageQuality.HD: "high",
}
_DALLE_QUALITY: dict[ImageQuality, str] = {
    ImageQuality.LOW: "standard",
    ImageQuality.MEDIUM: "standard",
    ImageQuality.STANDARD: "standard",
    ImageQuality.HIGH: "hd",
    ImageQuality.HD: "hd",
}


class ImageStyle(Enum):
    """Image style presets."""

    VIVID = "vivid"
    NATURAL = "natural"


@dataclass
class ImageGenerationConfig:
    """Configuration for image generation."""

    # Provider settings
    provider: ImageProvider = ImageProvider.OPENAI
    openai_api_key: str | None = None
    recraft_api_key: str | None = None
    gemini_api_key: str | None = None
    stability_api_key: str | None = None
    replicate_api_key: str | None = None
    local_api_url: str = "http://localhost:7860"  # A1111/ComfyUI

    # Model overrides (release ids can change; keep them swappable via config)
    openai_image_model: str = "gpt-image-1"  # set "gpt-image-2" once available on your account
    recraft_model: str = "recraftv3"
    gemini_flash_model: str = "gemini-2.5-flash-image"
    gemini_pro_model: str = "gemini-3-pro-image"
    # ElevenLabs Flows image models: gpt-image-2, gpt-image-2.5-{flare,sunburst},
    # gemini-2.5-flash-image / gemini-3-pro-image / gemini-3.1-*, seedream-5-{lite,pro}.
    # gpt-image-1 and 1.5 were retired by Flows.
    eleven_model: str = "gpt-image-2.5-sunburst"
    # Replicate model slug for --provider kontext (flux-kontext-max is the stronger, dearer one).
    kontext_model: str = "black-forest-labs/flux-kontext-pro"

    # Default generation parameters
    default_size: ImageSize = ImageSize.SQUARE_LARGE
    default_quality: ImageQuality = ImageQuality.STANDARD
    default_style: ImageStyle = ImageStyle.VIVID

    # Output settings — respects NAVIG_DATA_DIR and expands ~ correctly.
    output_dir: str = field(
        default_factory=lambda: str(media_dir("images"))
    )
    save_locally: bool = True

    # Rate limiting
    max_concurrent: int = 2
    rate_limit_delay: float = 1.0

    @classmethod
    def from_env(cls) -> ImageGenerationConfig:
        """Create config from environment variables + the NAVIG vault.

        Keys resolve through the shared media resolver (env → vault), so a key
        stored in the Deck vault UI works without exporting an env var.
        """
        from navig_media_core.tools.media_providers import resolve_media_key

        keys: dict[str, str | None] = {
            "openai": resolve_media_key("openai", "OPENAI_API_KEY"),
            "recraft": resolve_media_key("recraft", "RECRAFT_API_KEY"),
            "google": resolve_media_key("google", "GEMINI_API_KEY", "GOOGLE_API_KEY"),
            "stability": resolve_media_key("stability", "STABILITY_API_KEY"),
            "replicate": resolve_media_key("replicate", "REPLICATE_API_TOKEN"),
        }
        # Model ids are swappable — release ids change (e.g. Recraft V4.1). Honor
        # an env var / `navig config set generate.<key>` override, else the default.
        defaults = cls()
        return cls(
            provider=_resolve_default_provider(keys),
            openai_api_key=keys["openai"],
            recraft_api_key=keys["recraft"],
            gemini_api_key=keys["google"],
            stability_api_key=keys["stability"],
            replicate_api_key=keys["replicate"],
            local_api_url=os.environ.get("LOCAL_IMAGE_API_URL", "http://localhost:7860"),
            kontext_model=os.environ.get("KONTEXT_MODEL")
            or _config_get("generate.kontext_model")
            or defaults.kontext_model,
            openai_image_model=os.environ.get("OPENAI_IMAGE_MODEL")
            or _config_get("generate.openai_image_model")
            or defaults.openai_image_model,
            recraft_model=os.environ.get("RECRAFT_MODEL")
            or _config_get("generate.recraft_model")
            or defaults.recraft_model,
            # Quality/size are the two knobs `navig generate` used to ignore: the
            # generator has always accepted them, but nothing on the CLI path set
            # them, so every image ran at "standard" (= OpenAI medium) even after
            # `navig config set generate.default_quality high`.
            default_quality=_config_image_quality(defaults.default_quality),
            default_size=_config_image_size(defaults.default_size),
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ImageGenerationConfig:
        """Create config from dictionary."""
        return cls(
            provider=ImageProvider(data.get("provider", "openai")),
            openai_api_key=data.get("openai_api_key"),
            recraft_api_key=data.get("recraft_api_key"),
            gemini_api_key=data.get("gemini_api_key"),
            stability_api_key=data.get("stability_api_key"),
            local_api_url=data.get("local_api_url", "http://localhost:7860"),
            default_size=ImageSize(data.get("default_size", "1024x1024")),
            default_quality=ImageQuality(data.get("default_quality", "standard")),
            default_style=ImageStyle(data.get("default_style", "vivid")),
            output_dir=data.get("output_dir") or str(media_dir("images")),
            save_locally=data.get("save_locally", True),
        )


@dataclass
class GeneratedImage:
    """A generated image result."""

    prompt: str
    revised_prompt: str | None  # Provider's enhanced prompt
    provider: ImageProvider
    size: str

    # Image data (one of these will be set)
    url: str | None = None  # Remote URL
    b64_data: str | None = None  # Base64 encoded data
    local_path: str | None = None  # Local file path

    # Metadata
    generation_time: float = 0.0
    model: str | None = None
    seed: int | None = None
    created_at: datetime = field(default_factory=datetime.now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt": self.prompt,
            "revised_prompt": self.revised_prompt,
            "provider": self.provider.value,
            "size": self.size,
            "url": self.url,
            "local_path": self.local_path,
            "generation_time": self.generation_time,
            "model": self.model,
            "seed": self.seed,
            "created_at": self.created_at.isoformat(),
        }

    async def save_to_file(self, filepath: str) -> str:
        """
        Save image to file.

        Args:
            filepath: Destination file path

        Returns:
            Actual saved path
        """
        path = Path(filepath).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)

        if self.b64_data:
            # Decode and save
            data = base64.b64decode(self.b64_data)
            path.write_bytes(data)
            self.local_path = str(path)
            return str(path)

        elif self.url and HTTPX_AVAILABLE:
            # Download from URL
            async with httpx.AsyncClient() as client:
                response = await client.get(self.url)
                response.raise_for_status()
                path.write_bytes(response.content)
                self.local_path = str(path)
                return str(path)

        raise ValueError("No image data available to save")


class ImageGenerator:
    """
    Multi-provider image generation client.

    Usage:
        generator = ImageGenerator()
        image = await generator.generate("A sunset over mountains")
    """

    def __init__(self, config: ImageGenerationConfig | None = None):
        """
        Initialize image generator.

        Args:
            config: Generation configuration
        """
        if not HTTPX_AVAILABLE:
            raise ImportError("httpx is required for image generation. Install: pip install httpx")

        self.config = config or ImageGenerationConfig.from_env()
        self._client: httpx.AsyncClient | None = None
        self._semaphore = asyncio.Semaphore(self.config.max_concurrent)

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=120.0)
        return self._client

    async def close(self):
        """Close HTTP client."""
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def generate(
        self,
        prompt: str,
        size: ImageSize | None = None,
        quality: ImageQuality | None = None,
        style: ImageStyle | None = None,
        n: int = 1,
        provider: ImageProvider | None = None,
        save: bool = True,
        seed: int | None = None,
        reference_images: list[str] | None = None,
    ) -> list[GeneratedImage]:
        """
        Generate images from a text prompt.

        Args:
            prompt: Text description of the image
            size: Image size
            quality: Quality level
            style: Style preset
            n: Number of images to generate
            provider: Provider to use (overrides config)
            save: Whether to save locally
            seed: Optional generation seed. Honored by providers that support it
                (Stability, local A1111); ignored by providers without a seed
                param (OpenAI, Recraft, Gemini) — reproducibility is best-effort.

        Returns:
            List of GeneratedImage objects
        """
        chosen = provider  # an explicit choice is never swapped for a fallback
        provider = provider or self.config.provider
        if reference_images and provider == ImageProvider.KONTEXT and len(reference_images) > 1:
            raise ValueError("kontext takes one reference image — pass a single --ref")
        if reference_images and provider not in (ImageProvider.GEMINI_FLASH, ImageProvider.GEMINI_PRO,
                                                 ImageProvider.KONTEXT):
            # Silently ignoring the references would generate something else than asked for.
            raise ValueError("reference images are supported by the gemini and kontext providers "
                             "(--provider gemini_flash | gemini_pro | kontext)")
        size = size or self.config.default_size
        quality = quality or self.config.default_quality
        style = style or self.config.default_style

        async with self._semaphore:
            try:
                images = await self._dispatch(provider, prompt, size, quality, style, n,
                                              seed, reference_images)
            except Exception as exc:  # noqa: BLE001 — re-raised unless a spent default falls through
                if chosen is not None or not _is_spent(exc):
                    raise
                images = await self._fall_through_spent(provider, exc, prompt, size, quality,
                                                        style, n, seed, reference_images)

        # Save locally if requested
        if save and self.config.save_locally:
            output_dir = Path(self.config.output_dir).expanduser()
            output_dir.mkdir(parents=True, exist_ok=True)

            for i, img in enumerate(images):
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                filename = f"image_{timestamp}_{i}.png"
                filepath = output_dir / filename

                try:
                    await img.save_to_file(str(filepath))
                except Exception as e:
                    logger.warning("Failed to save image: %s", e)

        return images

    async def _generate_openai(
        self,
        prompt: str,
        size: ImageSize,
        quality: ImageQuality,
        style: ImageStyle,
        n: int,
    ) -> list[GeneratedImage]:
        """Generate images using OpenAI DALL-E."""
        api_key = self.config.openai_api_key or os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise ValueError("OpenAI API key not configured")

        client = await self._get_client()

        start_time = datetime.now()

        response = await client.post(
            "https://api.openai.com/v1/images/generations",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": "dall-e-3",
                "prompt": prompt,
                "n": min(n, 1),  # DALL-E 3 only supports n=1
                "size": size.value,
                "quality": _DALLE_QUALITY.get(quality, "standard"),
                "style": style.value,
                "response_format": "url",
            },
        )

        response.raise_for_status()
        data = response.json()

        generation_time = (datetime.now() - start_time).total_seconds()

        images = []
        for item in data.get("data", []):
            images.append(
                GeneratedImage(
                    prompt=prompt,
                    revised_prompt=item.get("revised_prompt"),
                    provider=ImageProvider.OPENAI,
                    size=size.value,
                    url=item.get("url"),
                    generation_time=generation_time,
                    model="dall-e-3",
                )
            )

        # DALL-E 3 only generates 1 image, so loop for multiple
        if n > 1:
            for _ in range(n - 1):
                await asyncio.sleep(self.config.rate_limit_delay)
                more = await self._generate_openai(prompt, size, quality, style, 1)
                images.extend(more)

        return images

    def _model_for(self, provider: ImageProvider) -> str | None:
        return getattr(self.config, "kontext_model", None) if provider == ImageProvider.KONTEXT else None

    async def _billed(self, provider: ImageProvider, count: int, what: str, call):
        """Run a paid ``call`` under the daily image budget (tools/spend_guard.py): the
        estimated price is booked before the request and given back if it fails."""
        from navig_generate.tools import spend_guard  # noqa: PLC0415

        booking = spend_guard.reserve(provider.value, count, model=self._model_for(provider), what=what)
        try:
            return await call()
        except BaseException:
            spend_guard.refund(booking)
            raise

    async def _dispatch(self, provider: ImageProvider, prompt: str, size: ImageSize,
                        quality: ImageQuality, style: ImageStyle, n: int, seed: int | None,
                        reference_images: list[str] | None) -> list[GeneratedImage]:
        """One provider, one request — no fallback here — booked against the daily budget."""
        count = max(1, min(n, 4)) if provider == ImageProvider.KONTEXT else max(1, n)
        return await self._billed(provider, count, "generate", lambda: self._dispatch_unbilled(
            provider, prompt, size, quality, style, n, seed, reference_images))

    async def _dispatch_unbilled(self, provider: ImageProvider, prompt: str, size: ImageSize,
                                 quality: ImageQuality, style: ImageStyle, n: int, seed: int | None,
                                 reference_images: list[str] | None) -> list[GeneratedImage]:
        if provider == ImageProvider.OPENAI:
            return await self._generate_openai(prompt, size, quality, style, n)
        if provider == ImageProvider.OPENAI_GPT_IMAGE:
            return await self._generate_openai_gpt_image(prompt, size, quality, n)
        if provider == ImageProvider.RECRAFT:
            return await self._generate_recraft(prompt, size, n)
        if provider in (ImageProvider.GEMINI_FLASH, ImageProvider.GEMINI_PRO):
            return await self._generate_gemini(prompt, provider, n,
                                               reference_images=reference_images,
                                               size=size.value)
        if provider == ImageProvider.STABILITY:
            return await self._generate_stability(prompt, size, n, seed)
        if provider == ImageProvider.LOCAL:
            return await self._generate_local(prompt, size, n, seed)
        if provider == ImageProvider.ELEVENLABS:
            return await self._generate_elevenlabs(prompt, size, n, seed)
        if provider == ImageProvider.KONTEXT:
            ref = (reference_images or [None])[0]
            return [await self._generate_kontext(prompt, image_path=ref, size=size.value, seed=seed)
                    for _ in range(max(1, min(n, 4)))]
        raise ValueError(f"Unsupported provider: {provider}")

    def _has_key(self, provider: ImageProvider) -> bool:
        if provider in (ImageProvider.OPENAI, ImageProvider.OPENAI_GPT_IMAGE):
            return bool(self.config.openai_api_key or os.environ.get("OPENAI_API_KEY"))
        if provider in (ImageProvider.GEMINI_FLASH, ImageProvider.GEMINI_PRO):
            return bool(self._gemini_key())
        if provider == ImageProvider.RECRAFT:
            return bool(self.config.recraft_api_key or os.environ.get("RECRAFT_API_KEY"))
        if provider == ImageProvider.STABILITY:
            return bool(self.config.stability_api_key or os.environ.get("STABILITY_API_KEY"))
        return False

    async def _fall_through_spent(self, failed: ImageProvider, first: Exception, prompt: str,
                                  size: ImageSize, quality: ImageQuality, style: ImageStyle,
                                  n: int, seed: int | None,
                                  reference_images: list[str] | None) -> list[GeneratedImage]:
        """The DEFAULT provider's account is spent: try one provider per other billing
        account that holds a key, in ``_SPENT_FALLBACK`` order, until one renders.

        Measured 2026-12-15: the default gemini_pro answered 402 and openai 429 "no
        credits" while a recraft key sat unused — every plain `gen` failed. A second
        spent account is skipped the same way; any other error is raised as it is,
        and when every account is spent the FIRST error is what the operator sees."""
        dead = {_ACCOUNT.get(failed, failed.value)}
        last: Exception = first
        for candidate in _SPENT_FALLBACK:
            account = _ACCOUNT[candidate]
            if account in dead or not self._has_key(candidate):
                continue
            if reference_images and candidate not in _TAKES_REFERENCES:
                continue  # a fallback must not silently drop the references
            logger.warning(
                "%s image account is spent (%s) — this render falls through to %s. "
                "Pin a provider with `navig config set generate.image_provider <id>`.",
                _ACCOUNT.get(failed, failed.value), str(last)[:120], candidate.value,
            )
            try:
                return await self._dispatch(candidate, prompt, size, quality, style, n,
                                            seed, reference_images)
            except Exception as again:  # noqa: BLE001 — another spent account is skipped
                if not _is_spent(again):
                    raise
                dead.add(account)
                failed, last = candidate, again
        raise first

    def _gemini_key(self) -> str | None:
        return self.config.gemini_api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")

    def _can_fall_to_gemini(self, exc: Exception) -> bool:
        """True when ``exc`` is a SPENT OpenAI account (no credits, quota used up)
        and a Gemini key is configured — then the default provider falls through
        to Gemini Pro instead of failing. A rate limit, a bad prompt or a refused
        model is not a spent account and is raised as it is."""
        status = getattr(getattr(exc, "response", None), "status_code", None)
        text = str(exc).lower()
        spent = status == 429 and any(k in text for k in ("credit", "quota", "billing"))
        if not spent or not self._gemini_key():
            return False
        logger.warning(
            "OpenAI image account is spent (%s) — this render falls through to Gemini Pro. "
            "Pin it with `navig config set generate.image_provider gemini_pro`.",
            str(exc)[:120],
        )
        return True

    def _raise_for_openai_status(self, response: Any, *, what: str) -> None:
        """Raise a *diagnosable* error for a failed OpenAI image call.

        httpx's own message for a 400 is "Client error '400 Bad Request' for url
        …", which names neither the reason nor the fix. The reason an install
        that worked six months ago stops working is usually the configured image
        model: gpt-image-1 stays listed under /v1/models after it stops being
        callable for an account, so every render 400s and the ledger shows only
        failures. Say that, and say which config key to change.
        """
        if response.is_success:
            return

        message = ""
        param = ""
        try:
            error = (response.json() or {}).get("error") or {}
            message = str(error.get("message") or "")
            param = str(error.get("param") or "")
        except Exception:  # not JSON: a gateway or HTML error page
            message = (response.text or "")[:300]
        detail = f"HTTP {response.status_code}" + (f": {message}" if message else "")

        if param == "model" or "does not exist" in message.lower():
            model = self.config.openai_image_model
            raise ValueError(
                f"OpenAI rejected the image model {model!r} for {what} ({detail}). "
                "That id is not callable on this account any more. Point NAVIG at one "
                "it does serve, then retry:\n"
                "  navig config set generate.openai_image_model <model-id>\n"
                "The ids the key can use are the image entries of "
                "https://api.openai.com/v1/models — listing them is free."
            )

        if httpx is None:  # no client could have sent this, but never mask a real error
            raise RuntimeError(detail)
        raise httpx.HTTPStatusError(detail, request=response.request, response=response)

    async def _generate_openai_gpt_image(
        self,
        prompt: str,
        size: ImageSize,
        quality: ImageQuality,
        n: int,
    ) -> list[GeneratedImage]:
        """Generate images using OpenAI gpt-image (returns base64, supports edits)."""
        api_key = self.config.openai_api_key or os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise ValueError("OpenAI API key not configured")

        client = await self._get_client()
        # gpt-image accepts 1024x1024, 1536x1024, 1024x1536, or "auto".
        gpt_size = size.value if size.value in {"1024x1024", "1536x1024", "1024x1536"} else "1024x1024"
        # gpt-image quality vocabulary: low | medium | high.
        gpt_quality = _OPENAI_GPT_QUALITY.get(quality, "medium")

        start_time = datetime.now()
        response = await client.post(
            "https://api.openai.com/v1/images/generations",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": self.config.openai_image_model,
                "prompt": prompt,
                "n": max(1, min(n, 4)),
                "size": gpt_size,
                "quality": gpt_quality,
            },
        )
        self._raise_for_openai_status(response, what="image generation")
        data = response.json()
        generation_time = (datetime.now() - start_time).total_seconds()

        images = []
        for item in data.get("data", []):
            images.append(
                GeneratedImage(
                    prompt=prompt,
                    revised_prompt=item.get("revised_prompt"),
                    provider=ImageProvider.OPENAI_GPT_IMAGE,
                    size=gpt_size,
                    b64_data=item.get("b64_json"),
                    url=item.get("url"),
                    generation_time=generation_time,
                    model=self.config.openai_image_model,
                )
            )
        return images

    async def _generate_recraft(
        self,
        prompt: str,
        size: ImageSize,
        n: int,
    ) -> list[GeneratedImage]:
        """Generate images using Recraft V3 (raster or vector).

        Uses the `recraft_model` config field — set it to "recraftv3_vector" for
        SVG/vector output. Recraft's OpenAI-compatible endpoint returns URLs.
        """
        api_key = self.config.recraft_api_key or os.environ.get("RECRAFT_API_KEY")
        if not api_key:
            raise ValueError("Recraft API key not configured")

        client = await self._get_client()
        recraft_size = nearest_recraft_size(size.value)

        start_time = datetime.now()
        response = await client.post(
            "https://external.api.recraft.com/v1/images/generations",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "prompt": prompt,
                "model": self.config.recraft_model,
                "size": recraft_size,
                "n": max(1, min(n, 4)),
            },
        )
        response.raise_for_status()
        data = response.json()
        generation_time = (datetime.now() - start_time).total_seconds()

        images = []
        for item in data.get("data", []):
            images.append(
                GeneratedImage(
                    prompt=prompt,
                    revised_prompt=None,
                    provider=ImageProvider.RECRAFT,
                    size=recraft_size,
                    url=item.get("url"),
                    b64_data=item.get("b64_json"),
                    generation_time=generation_time,
                    model=self.config.recraft_model,
                )
            )
        return images

    async def _generate_kontext(
        self,
        prompt: str,
        *,
        image_path: str | None = None,
        size: str | None = None,
        seed: int | None = None,
    ) -> GeneratedImage:
        """One FLUX Kontext image on Replicate: an edit of ``image_path``, or text-to-image.

        The input goes up through Replicate's Files API (a multi-megabyte PNG is too big to
        inline), the prediction is created with ``Prefer: wait`` and polled to a terminal
        state, and the output URL comes back on the result. An edit keeps the source's
        aspect ratio; a fresh image takes the ratio nearest ``size``.
        """
        token = self.config.replicate_api_key or os.environ.get("REPLICATE_API_TOKEN")
        if not token:
            raise ValueError("Replicate API token not configured (needed for --provider kontext)")
        client = await self._get_client()
        auth = {"Authorization": f"Bearer {token}"}
        start = datetime.now()
        model = self.config.kontext_model

        inputs: dict[str, Any] = {"prompt": prompt, "output_format": "png", "safety_tolerance": 2}
        if image_path:
            src = Path(image_path)
            up = await client.post("https://api.replicate.com/v1/files", headers=auth,
                                   files={"content": (src.name, src.read_bytes(),
                                                      mimetypes.guess_type(src.name)[0] or "image/png")})
            _image_check(up, f"kontext: uploading {src.name}")
            url = ((up.json() or {}).get("urls") or {}).get("get")
            if not url:
                raise RuntimeError(f"kontext: Replicate accepted {src.name} but returned no URL")
            inputs.update(input_image=url, aspect_ratio="match_input_image")
        else:
            ratio, _ = eleven_aspect_and_resolution(ImageSize(size) if size else self.config.default_size)
            inputs["aspect_ratio"] = ratio
        if seed is not None:
            inputs["seed"] = seed

        resp = await client.post(f"https://api.replicate.com/v1/models/{model}/predictions",
                                 headers={**auth, "Prefer": "wait=60"}, json={"input": inputs})
        _image_check(resp, f"kontext ({model})")
        body = resp.json() or {}
        deadline = start.timestamp() + 300
        while body.get("status") in ("starting", "processing"):
            if datetime.now().timestamp() > deadline:
                raise TimeoutError(f"kontext ({model}) did not finish in 5 minutes")
            await asyncio.sleep(2)
            poll = await client.get(body["urls"]["get"], headers=auth)
            _image_check(poll, f"kontext ({model})")
            body = poll.json() or {}
        if body.get("status") != "succeeded":
            raise RuntimeError(f"kontext ({model}) {body.get('status')}: {body.get('error') or 'no detail'}")
        output = body.get("output")
        url = output[0] if isinstance(output, list) and output else output
        if not url:
            raise RuntimeError(f"kontext ({model}) succeeded but returned no image")
        return GeneratedImage(
            prompt=prompt,
            revised_prompt=None,
            provider=ImageProvider.KONTEXT,
            size=_image_size(image_path) if image_path else (size or self.config.default_size.value),
            url=str(url),
            generation_time=(datetime.now() - start).total_seconds(),
            model=model,
            seed=seed,
        )

    async def _generate_gemini(
        self,
        prompt: str,
        provider: ImageProvider,
        n: int,
        reference_images: list[str] | None = None,
        size: str | None = None,
    ) -> list[GeneratedImage]:
        """Generate images using Google Gemini (Flash Image / Pro Image).

        Uses the Generative Language API `generateContent`; inline image bytes
        come back base64-encoded on the response parts. `size` (WxH) becomes the
        nearest aspect ratio the model accepts.
        """
        api_key = self.config.gemini_api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get(
            "GOOGLE_API_KEY"
        )
        if not api_key:
            raise ValueError("Google (Gemini) API key not configured")

        model = (
            self.config.gemini_pro_model
            if provider == ImageProvider.GEMINI_PRO
            else self.config.gemini_flash_model
        )
        client = await self._get_client()
        start_time = datetime.now()

        # Reference images ride along as inline data BEFORE the prompt: the model sees
        # "these are the subject/character" and paints them again in a new scene.
        content_parts: list[dict[str, Any]] = [{"text": prompt}]
        for ref in reference_images or []:
            from pathlib import Path as _P  # noqa: PLC0415
            import base64 as _b64  # noqa: PLC0415
            import mimetypes as _mt  # noqa: PLC0415

            path = _P(ref)
            if not path.is_file():
                raise ValueError(f"reference image not found: {path}")
            mime = _mt.guess_type(path.name)[0] or "image/png"
            content_parts.append({"inlineData": {"mimeType": mime,
                                                 "data": _b64.b64encode(path.read_bytes()).decode("ascii")}})

        generation_config: dict[str, Any] = {"responseModalities": ["IMAGE"]}
        if size:
            generation_config["imageConfig"] = {"aspectRatio": nearest_gemini_aspect(size)}

        images: list[GeneratedImage] = []
        # Gemini generateContent returns one image per call — loop for n.
        for _ in range(max(1, min(n, 4))):
            response = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                json={
                    "contents": [{"parts": content_parts}],
                    "generationConfig": generation_config,
                },
            )
            response.raise_for_status()
            data = response.json()
            generation_time = (datetime.now() - start_time).total_seconds()

            for cand in data.get("candidates", []):
                for part in cand.get("content", {}).get("parts", []):
                    inline = part.get("inlineData") or part.get("inline_data")
                    if inline and inline.get("data"):
                        images.append(
                            GeneratedImage(
                                prompt=prompt,
                                revised_prompt=None,
                                provider=provider,
                                size=size or "1024x1024",
                                b64_data=inline["data"],
                                generation_time=generation_time,
                                model=model,
                            )
                        )
            if n <= 1:
                break
            await asyncio.sleep(self.config.rate_limit_delay)
        return images

    async def _generate_stability(
        self,
        prompt: str,
        size: ImageSize,
        n: int,
        seed: int | None = None,
    ) -> list[GeneratedImage]:
        """Generate images using Stability AI."""
        api_key = self.config.stability_api_key or os.environ.get("STABILITY_API_KEY")
        if not api_key:
            raise ValueError("Stability API key not configured")

        client = await self._get_client()

        # Parse size
        width, height = map(int, size.value.split("x"))

        start_time = datetime.now()

        body: dict[str, Any] = {
            "text_prompts": [{"text": prompt, "weight": 1.0}],
            "cfg_scale": 7,
            "height": height,
            "width": width,
            "samples": n,
            "steps": 30,
        }
        if seed is not None:
            body["seed"] = seed

        response = await client.post(
            "https://api.stability.ai/v1/generation/stable-diffusion-xl-1024-v1-0/text-to-image",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json=body,
        )

        response.raise_for_status()
        data = response.json()

        generation_time = (datetime.now() - start_time).total_seconds()

        images = []
        for item in data.get("artifacts", []):
            images.append(
                GeneratedImage(
                    prompt=prompt,
                    revised_prompt=None,
                    provider=ImageProvider.STABILITY,
                    size=size.value,
                    b64_data=item.get("base64"),
                    generation_time=generation_time,
                    model="stable-diffusion-xl-1024-v1-0",
                    seed=item.get("seed"),
                )
            )

        return images

    async def _generate_local(
        self,
        prompt: str,
        size: ImageSize,
        n: int,
        seed: int | None = None,
    ) -> list[GeneratedImage]:
        """Generate images using local model (Automatic1111 API)."""
        client = await self._get_client()

        # Parse size
        width, height = map(int, size.value.split("x"))

        start_time = datetime.now()

        response = await client.post(
            f"{self.config.local_api_url}/sdapi/v1/txt2img",
            json={
                "prompt": prompt,
                "negative_prompt": "",
                "width": width,
                "height": height,
                "batch_size": n,
                "steps": 20,
                "cfg_scale": 7,
                "seed": seed if seed is not None else -1,
            },
        )

        response.raise_for_status()
        data = response.json()

        generation_time = (datetime.now() - start_time).total_seconds()

        images = []
        for b64_img in data.get("images", []):
            images.append(
                GeneratedImage(
                    prompt=prompt,
                    revised_prompt=None,
                    provider=ImageProvider.LOCAL,
                    size=size.value,
                    b64_data=b64_img,
                    generation_time=generation_time,
                    model="local",
                )
            )

        return images

    # ── ElevenLabs Flows (submit → poll → signed content_url) ────────────────
    async def _generate_elevenlabs(
        self, prompt: str, size: ImageSize, n: int, seed: int | None = None
    ) -> list[GeneratedImage]:
        """Generate via ElevenLabs Flows — the subscription already paying for audio.

        Same submit → poll → signed-URL dance as Flows video, and the same plan
        gate: a creator-tier key gets ``402 paid_plan_required`` ("This endpoint
        requires a Pro plan or above."), which ``_image_check`` surfaces from the
        BODY so the user is told to upgrade rather than shown a bare status code.
        ``content_url`` expires ~1h after the poll succeeds, so it is downloaded
        here rather than handed back for later.

        Two per-iteration facts: the poll deadline is taken per job (a shared
        deadline would leave a late batch member no budget and throw away images
        already completed — and already charged), and a caller-supplied ``seed``
        is offset by the iteration so a batch of N is N distinct images rather
        than the same deterministic render billed N times.
        """
        from navig_media_core.tools.media_providers import resolve_media_key

        key = resolve_media_key("elevenlabs", "ELEVENLABS_API_KEY", "ELEVEN_API_KEY")
        if not key:
            raise ValueError("ElevenLabs API key not configured")

        client = await self._get_client()
        headers = {"xi-api-key": key, "Content-Type": "application/json"}
        model = self.config.eleven_model
        images: list[GeneratedImage] = []

        for idx in range(max(1, min(n, 4))):
            iter_start = datetime.now()
            body = eleven_image_body(
                model, prompt, size, None if seed is None else int(seed) + idx
            )
            resp = await client.post(
                "https://api.elevenlabs.io/v1/flows/image",
                headers=headers,
                json=body,
            )
            _image_check(resp, f"ElevenLabs Flows image ({model})")
            gen_id = (resp.json() or {}).get("id")
            if not gen_id:
                raise RuntimeError("ElevenLabs Flows accepted the job but returned no id")

            deadline = iter_start.timestamp() + 180.0
            while True:
                poll = await client.get(
                    f"https://api.elevenlabs.io/v1/flows/image/{gen_id}", headers=headers
                )
                _image_check(poll, "ElevenLabs Flows image poll")
                state = poll.json() or {}
                status = state.get("status")
                if status == "completed":
                    url = state.get("content_url")
                    if not url:
                        raise RuntimeError(
                            "ElevenLabs Flows image completed but returned no content_url"
                        )
                    dl = await client.get(url)
                    _image_check(dl, "ElevenLabs Flows image download")
                    images.append(
                        GeneratedImage(
                            prompt=prompt,
                            revised_prompt=None,
                            provider=ImageProvider.ELEVENLABS,
                            size=size.value,
                            b64_data=base64.b64encode(dl.content).decode("ascii"),
                            generation_time=(datetime.now() - iter_start).total_seconds(),
                            model=model,
                        )
                    )
                    break
                if status == "failed":
                    # Failed generations are not charged — say why it failed.
                    raise RuntimeError(
                        "ElevenLabs Flows image failed: "
                        f"{state.get('error_message') or state.get('failure_reason') or 'unknown'}"
                    )
                if datetime.now().timestamp() > deadline:
                    raise TimeoutError(f"ElevenLabs Flows image timed out (id {gen_id})")
                await asyncio.sleep(2.0)

        return images

    async def edit(
        self,
        image_path: str,
        prompt: str,
        mask_path: str | None = None,
        provider: ImageProvider | None = None,
    ) -> GeneratedImage:
        """
        Instruction-edit an existing image.

        Default: the OpenAI gpt-image edits endpoint. With no mask, the whole image
        is edited to follow the prompt ("make this more normal, no cape"); with a
        mask, only the masked region is inpainted.

        `provider=gemini_pro|gemini_flash` sends the image to Gemini as the subject
        with the instruction, keeping the source's aspect ratio. Gemini has no mask.

        Args:
            image_path: Path to image to edit
            prompt: The edit instruction
            mask_path: Optional PNG mask (transparent = area to change), OpenAI only
            provider: Which model edits (omit = OpenAI gpt-image)

        Returns:
            Edited GeneratedImage (base64)
        """
        chosen = provider
        if provider is None and self.config.provider in (ImageProvider.GEMINI_FLASH, ImageProvider.GEMINI_PRO):
            # No --provider: the configured default edits when it can (a mask still
            # needs OpenAI's inpainting).
            provider = None if mask_path else self.config.provider
        if provider in (ImageProvider.GEMINI_FLASH, ImageProvider.GEMINI_PRO):
            if mask_path:
                raise ValueError("a mask needs the OpenAI edit (gemini edits the whole image)")
            images = await self._billed(provider, 1, "edit", lambda: self._generate_gemini(
                prompt, provider, 1, reference_images=[image_path], size=_image_size(image_path),
            ))
            if not images:
                raise ValueError("gemini returned no image for this edit")
            return images[0]
        if provider == ImageProvider.KONTEXT:
            if mask_path:
                raise ValueError("a mask needs the OpenAI edit (kontext edits the whole image)")
            return await self._billed(provider, 1, "edit",
                                      lambda: self._generate_kontext(prompt, image_path=image_path))
        if provider not in (None, ImageProvider.OPENAI, ImageProvider.OPENAI_GPT_IMAGE):
            raise ValueError(f"edit supports openai_gpt_image, gemini_pro, gemini_flash or kontext, "
                             f"not {provider.value}")

        api_key = self.config.openai_api_key or os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise ValueError("OpenAI API key required for image editing")

        client = await self._get_client()
        image_data = Path(image_path).read_bytes()

        files = {
            "image": ("image.png", image_data, "image/png"),
            "prompt": (None, prompt),
            "model": (None, self.config.openai_image_model),
        }
        if mask_path:
            files["mask"] = ("mask.png", Path(mask_path).read_bytes(), "image/png")

        start_time = datetime.now()

        async def _send():
            reply = await client.post(
                "https://api.openai.com/v1/images/edits",
                headers={"Authorization": f"Bearer {api_key}"},
                files=files,
            )
            self._raise_for_openai_status(reply, what="image edit")
            return reply

        try:
            response = await self._billed(ImageProvider.OPENAI_GPT_IMAGE, 1, "edit", _send)
        except Exception as exc:  # noqa: BLE001 — re-raised unless spent + fallback
            if chosen is not None or mask_path or not self._can_fall_to_gemini(exc):
                raise
            return await self.edit(image_path, prompt, provider=ImageProvider.GEMINI_PRO)
        data = response.json()
        generation_time = (datetime.now() - start_time).total_seconds()

        item = data.get("data", [{}])[0]
        return GeneratedImage(
            prompt=prompt,
            revised_prompt=item.get("revised_prompt"),
            provider=ImageProvider.OPENAI_GPT_IMAGE,
            size=self.config.default_size.value,
            url=item.get("url"),
            b64_data=item.get("b64_json"),
            generation_time=generation_time,
            model=self.config.openai_image_model,
        )

    async def remove_background(self, image_path: str) -> GeneratedImage:
        """Remove the background of an image → transparent PNG (Recraft).

        Recraft's removeBackground is the reliable, production path for
        transparent-background objects (gpt-image can't do transparency).
        """
        api_key = self.config.recraft_api_key or os.environ.get("RECRAFT_API_KEY")
        if not api_key:
            raise ValueError("Recraft API key required for background removal")

        client = await self._get_client()
        image_data = Path(image_path).read_bytes()
        start_time = datetime.now()
        async def _send():
            reply = await client.post(
                "https://external.api.recraft.com/v1/images/removeBackground",
                headers={"Authorization": f"Bearer {api_key}"},
                files={"file": ("image.png", image_data, "image/png"),
                       "response_format": (None, "url")},
            )
            reply.raise_for_status()
            return reply

        response = await self._billed(ImageProvider.RECRAFT, 1, "remove-background", _send)
        data = response.json()
        generation_time = (datetime.now() - start_time).total_seconds()

        img = data.get("image") or (data.get("data") or [{}])[0]
        return GeneratedImage(
            prompt="[remove background]",
            revised_prompt=None,
            provider=ImageProvider.RECRAFT,
            size=self.config.default_size.value,
            url=img.get("url"),
            b64_data=img.get("b64_json"),
            generation_time=generation_time,
            model="recraft-removeBackground",
        )

    async def img2img(
        self,
        image_path: str,
        prompt: str,
        strength: float = 0.4,
    ) -> GeneratedImage:
        """Reference-based redesign: transform an image toward a prompt (Recraft).

        `strength` in [0,1] — how far to move from the source (low = subtle
        redesign, high = loose reinterpretation). Great for "redesign this civic
        character in our world's style".
        """
        api_key = self.config.recraft_api_key or os.environ.get("RECRAFT_API_KEY")
        if not api_key:
            raise ValueError("Recraft API key required for image-to-image")

        client = await self._get_client()
        image_data = Path(image_path).read_bytes()
        start_time = datetime.now()
        async def _send():
            reply = await client.post(
                "https://external.api.recraft.com/v1/images/imageToImage",
                headers={"Authorization": f"Bearer {api_key}"},
                files={
                    "file": ("image.png", image_data, "image/png"),
                    "prompt": (None, prompt),
                    "strength": (None, str(strength)),
                    "model": (None, self.config.recraft_model),
                    "response_format": (None, "url"),
                },
            )
            reply.raise_for_status()
            return reply

        response = await self._billed(ImageProvider.RECRAFT, 1, "img2img", _send)
        data = response.json()
        generation_time = (datetime.now() - start_time).total_seconds()

        img = data.get("image") or (data.get("data") or [{}])[0]
        return GeneratedImage(
            prompt=prompt,
            revised_prompt=None,
            provider=ImageProvider.RECRAFT,
            size=self.config.default_size.value,
            url=img.get("url"),
            b64_data=img.get("b64_json"),
            generation_time=generation_time,
            model=self.config.recraft_model,
        )


# Convenience functions


async def generate_image(
    prompt: str,
    provider: str = "openai",
    size: str = "1024x1024",
    **kwargs,
) -> GeneratedImage:
    """
    Generate a single image from a prompt.

    Args:
        prompt: Text description
        provider: Provider name ("openai", "stability", "local")
        size: Image size
        **kwargs: Additional arguments

    Returns:
        GeneratedImage
    """
    config = ImageGenerationConfig.from_env()
    config.provider = ImageProvider(provider)

    generator = ImageGenerator(config)
    try:
        images = await generator.generate(
            prompt,
            size=(
                ImageSize(size) if size in [s.value for s in ImageSize] else ImageSize.SQUARE_LARGE
            ),
            n=1,
            **kwargs,
        )
        return images[0] if images else None
    finally:
        await generator.close()


def is_image_generation_available() -> bool:
    """Check if image generation is available (any provider key resolvable)."""
    if not HTTPX_AVAILABLE:
        return False

    from navig_media_core.tools.media_providers import MEDIA_CATALOG, key_status

    return any(key_status(entry) for entry in MEDIA_CATALOG["image"])
