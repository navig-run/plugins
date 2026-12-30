"""Image generation: one self-contained prompt, one generated file.

The app generates images when the *prompt* asks for one (no menu entry, no image model in the
picker), so this module is the small, testable piece that writes that prompt. The style menu is a
short built-in set so an agent can say ``--style cartoon`` instead of describing a look; everything
else is the subject, the aspect ratio and the text rules.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

#: Aspect ratios the app renders well, with what they suit.
ASPECTS: dict[str, str] = {
    "16:9": "hero / banner / social card",
    "1:1": "icon / avatar / square post",
    "3:4": "vertical moodboard / character sheet",
    "4:3": "illustration / slide",
    "9:16": "story / phone wallpaper",
}

#: Deliberately short style descriptions — enough to steer the model, not a design system.
STYLES: dict[str, str] = {
    "none": "",
    "dark-premium": (
        "dark premium / aurora: near-black background, glowing violet-cyan-blue accent gradients, "
        "fine grid or particle texture, cinematic contrast, luminous edges, futuristic feel"
    ),
    "cartoon": (
        "modern 2D cartoon: cel-shaded, thick clean rounded outlines, flat colour blocks plus one "
        "soft gradient, bouncy friendly proportions, expressive face, warm rim light — not "
        "photorealistic, not a 3D render"
    ),
    "clay": (
        "claymorphism / soft 3D: rounded soft-clay objects, pastel palette, gentle diffuse shadows, "
        "matte material, friendly and tactile"
    ),
    "isometric": (
        "flat isometric illustration: stylized objects or characters on an isometric grid, bright "
        "friendly palette, soft long shadows, rounded shapes"
    ),
    "memphis": (
        "memphis / playful geometric: bold primary colours, squiggles, dots and geometric confetti, "
        "energetic layout, consumer-friendly"
    ),
    "brutalist": (
        "bold brutalist type: oversized grotesque headline dominating the frame, high-contrast "
        "black and white plus ONE loud accent, raw exposed grid, sticker accents"
    ),
    "editorial": (
        "editorial luxury minimal: plenty of negative space, refined thin serif or elegant light "
        "sans, muted premium palette, one hero element, calm magazine sophistication"
    ),
    "retro-y2k": (
        "retro-future / Y2K chrome: liquid chrome type and objects, iridescent holographic "
        "gradients, 3D bevels, early-2000s tech nostalgia, playful"
    ),
}

#: Rules that keep the output usable as an image rather than as text about an image.
_RULES = (
    "Create ONE image only. Render it at the requested aspect ratio, high resolution. "
    "No collage of multiple images, no screenshot of a document, no UI chrome around it."
)


class ImagePromptError(ValueError):
    """The request could not become a usable prompt."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


@dataclass
class ImageRequest:
    subject: str
    aspect: str = "16:9"
    style: str = "none"
    text: str = ""
    no_text: bool = False

    def prompt(self) -> str:
        subject = " ".join(str(self.subject or "").split())
        if not subject:
            raise ImagePromptError(
                "nothing to draw: describe the image in the prompt",
                'navig perplexity image "a red panda in a tree, cinematic light"',
            )
        aspect = self.aspect if self.aspect in ASPECTS else "16:9"
        style = STYLES.get(str(self.style or "none").strip().lower(), "")
        if self.style and str(self.style).strip().lower() not in STYLES:
            # An unknown style name is a description, not an error: pass it through.
            style = str(self.style).strip()

        lines = [
            "You are an image-generation model. Create a single image from this description.",
            "",
            f"Subject: {subject}",
            f"Aspect ratio: {aspect} ({ASPECTS[aspect]})",
        ]
        if style:
            lines.append(f"Style: {style}")
        if self.text:
            lines += [
                "",
                f'Text to render: render ONLY the exact text "{self.text}", spelled correctly, '
                "correctly kerned — no other words, no invented UI, no fake metrics.",
            ]
        elif self.no_text or True:
            lines += [
                "",
                "Text: no lettering, no words, no captions, no fake UI text unless asked.",
            ]
        lines += [
            "",
            "Negative: no watermark, no stock cliché, no messy edges, no gibberish text, "
            "no unrelated logos.",
            "",
            _RULES,
        ]
        return "\n".join(lines)


def slug(text: str, *, limit: int = 40) -> str:
    """A short alias-friendly slug for the conversation topic."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return (cleaned or "image")[:limit]


def media_first(result: dict[str, Any]) -> str:
    """The first generated file the delegation saved, or an error that says what happened."""
    media = [str(path) for path in result.get("media") or []]
    if media:
        return media[0]
    images = [str(url) for url in result.get("images") or []]
    if images:
        raise ImagePromptError(
            "the app generated an image but it was not saved locally",
            "run again with --media (the image command does this automatically)",
        )
    raise ImagePromptError(
        "the app answered without an image",
        "describe the picture in the subject, and keep the prompt self-contained",
    )
