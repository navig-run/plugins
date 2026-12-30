"""Animated character GIFs: one character, several poses, one timed loop.

The same recipe the SCHEMA broadcast cast (Ensina Nova, the pigeon) was built with, as one
command:

1. **Identity is locked to one reference.** Every pose is an edit of the *same* reference
   picture (never of the previous frame), so the character cannot drift across the loop.
   Without a reference, one master is generated first from a description.
2. **Each pose is painted on flat key green**, then keyed out here with a soft edge and the
   green spill pulled out of the rim (the "teal desk" fix: green capped at the red/blue mean).
3. **Frames are aligned to the base frame** by cross-correlating their alpha masks — a model
   moves the character a few pixels between edits, which reads as jitter in a loop.
4. **A timeline plays the poses** (``neutral:400,open:120,…``) into a looping GIF or animated
   WebP, cropped to the union of the frames.

The raw paints are kept next to the result (``<name>.frames/`` with ``animation.json``) so a
loop can be re-timed, re-coloured or re-sized with ``--frames`` at no cost.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

from .common import LabError, ingest_output, open_rgb, run_async

try:
    import numpy as np
except ImportError:  # pragma: no cover - numpy arrives with the plugin's extras
    np = None  # type: ignore[assignment]

KEY_GREEN = (0, 255, 0)
# Providers that redraw a reference image under an instruction. Kontext first: it keeps
# the subject best per dollar (measured on a lacquer-mask anchor, 2026-12-07).
EDITORS = ("kontext", "gemini_pro", "gemini_flash")
FORMATS = (".gif", ".webp")
MAX_POSES = 12
# A paint whose character is see-through inside its own outline used the key green ON the
# character (a red mask came back green, 2026-12-07: 3.4% holes; clean paints measured <= 0.5%).
LEAK_LIMIT = 0.015
# The flat colours a pose can be painted on, in order of preference. Blue is for characters that
# carry green themselves (keying green would eat them). Not magenta: asked for #FF00FF, FLUX
# Kontext painted a crimson pink that keyed on one paint in three (measured 2026-12-13).
SCREENS = {"green": "#00FF00", "blue": "#0000FF"}
# Hue windows (degrees) a screen colour damages: green reaches into teal and cyan, even pale
# (a 0.2-saturation teal shell came out patchy on green).
SCREEN_HUES = {"green": (75, 200), "blue": (205, 265)}
# Above this share of the character in green's window (measured 2026-12-13: a teal robot 46 %
# and 84 %, Ensina and the pigeon 0 %), paint on blue instead.
SCREEN_RISK = 0.05
LEAK_RETRIES = 2
DESPILL_MARGIN = 8
# A floor shadow keeps the backdrop's hue (measured 7-10 degrees off a crimson backdrop).
SHADOW_ANGLE = 10.0
MANIFEST = "animation.json"
# --quality for --provider kontext: the Replicate model and its list price per image (USD,
# replicate.com model pages, 2026-12). max holds a character steadier across poses, at 2x.
KONTEXT_QUALITY = {
    "standard": ("black-forest-labs/flux-kontext-pro", 0.04),
    "max": ("black-forest-labs/flux-kontext-max", 0.08),
}

# A preset is the drawings it needs (each one billed edit) and how they are played.
# Instructions say only what CHANGES — the frame prompt locks everything else.
PRESETS: dict[str, dict[str, Any]] = {
    "talk": {
        "about": "speaking to camera: lips move, an occasional blink",
        "poses": {
            "neutral": "a calm neutral expression, mouth closed, looking at the camera",
            "open": "speaking mid-word with the mouth clearly open (an 'ah' shape), same expression",
            "mid": "speaking with the mouth half open (an 'oh' shape), same expression",
            "blink": "a neutral expression with both eyes closed in a blink, mouth closed",
        },
        "timeline": "neutral:360,open:120,mid:110,open:130,neutral:150,mid:110,open:120,"
                    "neutral:420,blink:90,neutral:200,open:120,mid:120,neutral:300",
    },
    "idle": {
        "about": "alive while silent: blinks and glances",
        "poses": {
            "neutral": "a calm neutral expression, mouth closed, looking at the camera",
            "blink": "a neutral expression with both eyes closed in a blink",
            "glance": "the eyes glance to one side, head still, mouth closed",
        },
        "timeline": "neutral:1200,blink:90,neutral:900,glance:700,neutral:600,blink:90",
    },
    "nod": {
        "about": "agreeing: a small nod with a smile",
        "poses": {
            "neutral": "a calm neutral expression, looking at the camera",
            "down": "the head tilted slightly down mid-nod, a small smile",
            "smile": "a warm closed-mouth smile, looking at the camera",
        },
        "timeline": "neutral:300,down:180,smile:220,down:180,smile:600",
    },
    "laugh": {
        "about": "a short burst of laughter",
        "poses": {
            "neutral": "a calm neutral expression, looking at the camera",
            "laugh": "laughing with the mouth open and eyes squinting, shoulders raised a little",
            "grin": "a wide grin after laughing",
        },
        "timeline": "neutral:400,laugh:160,grin:140,laugh:160,grin:140,laugh:180,grin:700",
    },
    "wave": {
        "about": "a friendly hello",
        "poses": {
            "neutral": "a calm neutral expression, arms relaxed",
            "up": "smiling, one hand raised beside the face, palm toward the camera, waving",
            "tilt": "smiling, the same raised hand tilted to the other side mid-wave",
        },
        "timeline": "neutral:400,up:160,tilt:160,up:160,tilt:160,up:300,neutral:500",
    },
    "surprised": {
        "about": "a double take",
        "poses": {
            "neutral": "a calm neutral expression, looking at the camera",
            "shock": "shocked: eyes wide, eyebrows raised high, mouth open in surprise",
        },
        "timeline": "neutral:700,shock:120,neutral:120,shock:900",
    },
    "panic": {
        "about": "a small on-air panic",
        "poses": {
            "neutral": "a calm neutral expression, looking at the camera",
            "panic": "panicking: wide eyes, tense grimace, both hands raised near the face",
            "sweat": "nervous: a forced smile, eyes darting sideways, a drop of sweat",
        },
        "timeline": "neutral:500,panic:140,sweat:160,panic:140,sweat:300,neutral:500",
    },
    "think": {
        "about": "thinking it over, then an idea lands",
        "poses": {
            "neutral": "a calm neutral expression, looking at the camera",
            "ponder": "thinking: eyes looking up and to one side, one hand on the chin",
            "idea": "eyes wide and bright with a sudden idea, one finger raised, a small smile",
        },
        "timeline": "neutral:400,ponder:1100,neutral:120,ponder:700,idea:900,neutral:300",
    },
    "cheer": {
        "about": "a celebration: fists up",
        "poses": {
            "neutral": "a calm neutral expression, arms relaxed",
            "cheer": "cheering with a big open smile, both arms raised high, fists up",
            "pump": "a happy fist pump, one fist pulled down at chest height, eyes squeezed in joy",
        },
        "timeline": "neutral:300,cheer:220,pump:180,cheer:220,pump:180,cheer:600,neutral:300",
    },
    "point": {
        "about": "presenting something off to the side",
        "poses": {
            "neutral": "a calm neutral expression, looking at the camera",
            "point": "smiling, one arm extended pointing to the side, looking at the camera",
            "look": "still pointing to the side, now glancing toward where the hand points",
        },
        "timeline": "neutral:400,point:600,look:500,point:700,neutral:300",
    },
    "reporter": {
        "about": "a TV news read: talk, point to camera, a knowing look",
        "poses": {
            "neutral": "a composed news-anchor expression, mouth closed, looking at the camera",
            "talk": "reading the news mid-sentence, mouth open, composed",
            "point": "pointing one finger toward the camera while speaking, confident",
            "smug": "one eyebrow raised with a knowing half smile",
        },
        "timeline": "neutral:400,talk:130,neutral:110,talk:130,neutral:300,point:500,talk:130,"
                    "point:400,neutral:250,smug:900,neutral:300",
    },
}

# Say "edit", never "redraw" or "animation frame": an edit model reads those as "restyle as a
# cartoon" (a photoreal anchor came back flat-shaded from FLUX Kontext, 2026-12-07).
FRAME_PROMPT = (
    "Edit this image. Change ONLY this: {pose}. Keep everything else exactly as it is: the same "
    "character, face, hair, body, outfit, accessories and colours; the same rendering style (a "
    "photo stays a photo, a 3D render stays a render, a drawing stays a drawing); the same "
    "lighting, camera angle, framing, crop and scale; and every object the character sits or "
    "stands at (desk, chair, props) in the same place — nothing moves, grows or shrinks. "
    "Replace only the background behind them with one perfectly flat pure {colour} colour "
    "({hex}): no gradient, no shadow, no texture, no text. Do not use that {colour} on the character."
)
# The master is only the reference every pose is edited from — never keyed itself. A neutral
# grey keeps a screen colour from tinting the design (a teal robot drawn on green came out green).
MASTER_PROMPT = (
    "A single character for an animation: {description}. One character only, the full upper body "
    "centred with space around it, facing the camera, a calm neutral expression with the mouth "
    "closed. Clean, consistent design. The background is one plain flat light grey (#D0D0D0): "
    "no gradient, no floor, no shadow, no props, no text."
)


@dataclass
class AnimateResult:
    output: str | None
    frames_dir: str | None
    poses: list[str]
    timeline: list[tuple[str, int]]
    size: tuple[int, int] | None
    billed_edits: int
    dry_run: bool = False
    ingested: bool = False
    est_cost_usd: float | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- #
# plan: poses + timeline
# --------------------------------------------------------------------------- #
def parse_poses(specs: list[str]) -> dict[str, str]:
    """``name=instruction`` pairs, in order."""
    poses: dict[str, str] = {}
    for spec in specs:
        name, sep, text = spec.partition("=")
        name, text = name.strip(), text.strip()
        if not sep or not name or not text:
            raise LabError(f"--pose must be name=instruction, e.g. blink='both eyes closed' (got {spec!r})")
        if not name.replace("-", "").replace("_", "").isalnum():
            raise LabError(f"pose name {name!r} must be letters, digits, - or _ (it becomes a file name)")
        poses[name] = text
    return poses


def parse_timeline(spec: str | None, poses: list[str], default_ms: int) -> list[tuple[str, int]]:
    """``name:ms,name,…`` → steps; no spec plays every pose once at ``default_ms``."""
    if default_ms < 20:
        raise LabError("--ms must be at least 20 (browsers clamp shorter GIF frames)")
    if not spec:
        return [(p, default_ms) for p in poses]
    steps: list[tuple[str, int]] = []
    for item in (s.strip() for s in spec.split(",")):
        if not item:
            continue
        name, _, ms = item.partition(":")
        name = name.strip()
        if name not in poses:
            raise LabError(f"timeline names a pose that is not drawn: {name!r} (poses: {', '.join(poses)})")
        try:
            dur = int(ms) if ms.strip() else default_ms
        except ValueError as exc:
            raise LabError(f"timeline step {item!r}: the duration must be whole milliseconds") from exc
        if dur < 20:
            raise LabError(f"timeline step {item!r}: at least 20 ms per step")
        steps.append((name, dur))
    if not steps:
        raise LabError("the timeline is empty")
    return steps


def plan(preset: str | None, pose_specs: list[str], timeline: str | None, ms: int) -> tuple[dict[str, str], list[tuple[str, int]]]:
    """The drawings to make and the order they play in."""
    poses: dict[str, str] = {}
    preset_timeline = None
    if preset in ("none", ""):
        preset = None
    if preset:
        if preset not in PRESETS:
            raise LabError(f"no such preset {preset!r} — one of: {', '.join(PRESETS)}")
        poses.update(PRESETS[preset]["poses"])
        preset_timeline = PRESETS[preset]["timeline"]
    custom = parse_poses(pose_specs)
    poses.update(custom)  # a --pose overrides a preset pose of the same name
    if not poses:
        raise LabError("give a --preset (see --list-presets) or at least one --pose name=instruction")
    if timeline is None and custom and preset_timeline:
        # Extra poses the preset's timeline never plays would be paid for and unused.
        unused = [p for p in custom if f"{p}:" not in preset_timeline and p not in PRESETS[preset]["poses"]]
        if unused:
            preset_timeline += "," + ",".join(f"{p}:{ms * 3}" for p in unused)
    steps = parse_timeline(timeline or preset_timeline, list(poses), ms)
    # Paint only what plays: a --timeline over a few poses must not bill the whole default preset.
    played = dict.fromkeys(n for n, _ in steps)
    poses = {n: poses[n] for n in played}
    if len(poses) > MAX_POSES:
        raise LabError(f"at most {MAX_POSES} poses per animation (each one is a billed edit)")
    return poses, steps


# --------------------------------------------------------------------------- #
# frames: key · despill · align · crop
# --------------------------------------------------------------------------- #
def _need_numpy() -> None:
    if np is None:
        raise LabError("numpy required for animation: pip install numpy")


def _keyness(rgb: "np.ndarray", screen: str) -> "np.ndarray":
    """How strongly each pixel is the screen colour: green ``G - max(R, B)``, blue ``B - max(R, G)``."""
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    if screen == "blue":
        return b - np.maximum(r, g)
    return g - np.maximum(r, b)


def _border(img: Image.Image) -> "np.ndarray":
    a = np.asarray(img.convert("RGB"), dtype="int16")
    return np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]])


def screen_of(img: Image.Image) -> str | None:
    """The flat screen colour an opaque frame was painted on (its border), or None."""
    _need_numpy()
    border = _border(img)
    for screen in SCREENS:
        if float(np.mean(_keyness(border, screen) > 60)) > 0.6:
            return screen
    return None


def is_keyable(img: Image.Image) -> bool:
    """A paint ``to_cutout`` can cut out: on a screen colour, or on another flat saturated colour."""
    return screen_of(img) is not None or flat_chroma(img) is not None


def looks_keyed(img: Image.Image) -> bool:
    """An opaque frame whose border is mostly a flat screen colour (a paint waiting to be keyed)."""
    return screen_of(img) is not None


def screen_risk(img: Image.Image, screen: str) -> float:
    """Share of the character whose colour sits near ``screen``'s hue — what keying would eat or tint.

    Hue, not channel lead: a teal shell barely out-greens its blue on a grey backdrop, yet a
    model painting it on green tints it further and the key eats it. The character is the
    alpha of a cut-out, else whatever differs from the border's median colour (a busy photo keeps
    everything, which only over-counts), shrunk a few pixels so the spill a green-screen
    reference carries on its outline is not read as the character's colour.
    """
    from PIL import ImageFilter  # noqa: PLC0415

    _need_numpy()
    rgb = img.convert("RGB")
    if img.mode == "RGBA" and img.getchannel("A").getextrema()[0] < 250:
        outline = np.asarray(img.getchannel("A")) > 128
    else:
        a = np.asarray(rgb, dtype="float32")
        border = np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]])
        outline = np.linalg.norm(a - np.median(border, axis=0), axis=-1) > 60
    inner = Image.fromarray((outline * 255).astype("uint8")).filter(ImageFilter.MinFilter(11))
    figure = np.asarray(inner) > 0
    if not figure.any():
        return 0.0
    hsv = np.asarray(rgb.convert("HSV"), dtype="float32")[figure]
    hue, sat, val = hsv[:, 0] * (360 / 255), hsv[:, 1] / 255, hsv[:, 2] / 255
    lo, hi = SCREEN_HUES[screen]
    return float(np.mean((sat > 0.12) & (val > 0.2) & (hue >= lo) & (hue <= hi)))


def choose_screen(img: Image.Image) -> str:
    """Green unless the character itself is green-ish — then blue, whichever it uses less of."""
    risk = {s: screen_risk(img, s) for s in SCREENS}
    if risk["green"] <= SCREEN_RISK or risk["green"] <= risk["blue"]:
        return "green"
    return "blue"


def key_screen(img: Image.Image, screen: str = "green", lo: float = 40, hi: float = 110,
               level: float | None = None) -> Image.Image:
    """Key a flat screen colour to transparency with a soft edge, and pull its spill out of the rim.

    ``keyness`` (see ``_keyness``): at or above ``hi`` a pixel is background, at or below ``lo``
    it is the character, between the two it is a rim with partial alpha. Every kept pixel that
    leans toward the screen has that lean removed — the bounce a model paints onto hair and
    shoulders would otherwise ring the character in every frame. ``level`` is the keyness the
    screen was actually painted at: a model's "blue" is often a lighter (32, 117, 207), so the
    thresholds come down to meet it instead of leaving the backdrop half see-through.
    """
    _need_numpy()
    if level is not None:
        hi = min(hi, 0.85 * level)
        lo = min(lo, 0.45 * hi)
    rgb = np.asarray(img.convert("RGB"), dtype="float32")
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    k = _keyness(rgb, screen)
    alpha = np.clip((hi - k) / float(hi - lo), 0.0, 1.0)
    # Despill what leans toward the screen by more than a small margin: the green bounce on a
    # glossy desk (keyness 10-40) goes, a teal that sits on a blue screen (keyness ~1) stays.
    # A character that is itself the screen hue never gets that screen (``choose_screen``).
    rim = k > DESPILL_MARGIN
    if screen == "blue":
        b = np.where(rim, np.minimum(b, (r + g) / 2.0), b)
    else:
        g = np.where(rim, np.minimum(g, (r + b) / 2.0), g)
    out = np.stack([r, g, b, alpha * 255.0], axis=-1)
    if img.mode == "RGBA":  # a frame that already had transparency keeps it
        out[..., 3] *= np.asarray(img.getchannel("A"), dtype="float32") / 255.0
    return Image.fromarray(np.clip(out, 0, 255).astype("uint8"), "RGBA")


def key_green(img: Image.Image, lo: int = 40, hi: int = 110) -> Image.Image:
    """``key_screen`` on green (kept for callers that predate the blue screen)."""
    return key_screen(img, "green", lo, hi)


def flat_chroma(img: Image.Image) -> tuple[float, float, float] | None:
    """The border's colour when it is one flat, saturated colour that is not a known screen.

    A model asked for a screen sometimes paints another flat colour (asked for magenta, FLUX
    Kontext painted crimson, 2026-12-13). Only a saturated colour qualifies: a white, grey or
    black studio backdrop is a picture the operator may want kept as it is.
    """
    _need_numpy()
    border = _border(img).astype("float32")
    median = np.median(border, axis=0)
    if float(np.mean(np.linalg.norm(border - median, axis=-1) < 40)) < 0.85:
        return None
    hi, lo = float(median.max()), float(median.min())
    if hi < 80 or (hi - lo) / hi < 0.5:
        return None
    return float(median[0]), float(median[1]), float(median[2])


def key_flat(img: Image.Image, colour: tuple[float, float, float], lo: float = 35, hi: float = 80) -> Image.Image:
    """Key one flat colour by distance: within ``lo`` is background, beyond ``hi`` the character."""
    _need_numpy()
    rgb = np.asarray(img.convert("RGB"), dtype="float32")
    dist = np.linalg.norm(rgb - np.asarray(colour, dtype="float32"), axis=-1)
    alpha = np.clip((dist - lo) / float(hi - lo), 0.0, 1.0)
    out = np.concatenate([rgb, alpha[..., None] * 255.0], axis=-1)
    return Image.fromarray(np.clip(out, 0, 255).astype("uint8"), "RGBA")


def drop_shadow(src: Image.Image, cut: Image.Image, backdrop: "np.ndarray", max_angle: float = SHADOW_ANGLE) -> Image.Image:
    """Clear the floor shadow a model paints under the character: the backdrop colour, only darker.

    A shadow keeps the backdrop's hue at a lower brightness, so it is too far from the screen
    to key and stays as a smear at the feet (a crimson shadow survived the key, 2026-12-14). A
    pixel goes when its colour points the backdrop's way (within ``max_angle`` degrees), it is
    darker than the backdrop, it sits in the lower half of the character, and it touches the
    keyed background through such pixels. For the off-target flat colour only: on a screen the
    adaptive key fades a dark shadow, and a body shaded in the screen's hue must not be cut.
    """
    from PIL import ImageDraw  # noqa: PLC0415

    rgb = np.asarray(src.convert("RGB"), dtype="float32")
    ref = np.asarray(backdrop, dtype="float32")
    norm = np.linalg.norm(rgb, axis=-1)
    cos = (rgb @ ref) / (norm * float(np.linalg.norm(ref)) + 1e-6)
    angle = np.degrees(np.arccos(np.clip(cos, -1.0, 1.0)))
    shade = (angle < max_angle) & (norm > 40) & (norm < float(np.linalg.norm(ref)))
    alpha = np.asarray(cut.getchannel("A")).copy()
    solid = np.where((alpha > 200).any(axis=1))[0]
    if solid.size:  # a floor shadow lies under the character: leave the upper half alone
        shade[: (int(solid[0]) + int(solid[-1])) // 2] = False
    open_ = np.where((alpha < 16) | shade, 0, 255).astype("uint8")
    reach = Image.fromarray(np.pad(open_, 1)).copy()  # fromarray is read-only: floodfill would no-op
    ImageDraw.floodfill(reach, (0, 0), 100)
    drop = (np.asarray(reach)[1:-1, 1:-1] == 100) & shade
    if not drop.any():
        return cut
    alpha[drop] = 0
    out = cut.copy()
    out.putalpha(Image.fromarray(alpha))
    return out


def despeckle(img: Image.Image) -> Image.Image:
    """Clear specks of alpha that lie away from the character.

    A model's screen is never quite flat: a darker corner or a vignette keys to a few
    half-transparent pixels, and one of them in a corner stretches the union crop to the whole
    canvas (a 1024 px paint stayed 1024 px, the character a third of the GIF, 2026-12-14).
    The mask is opened on a quarter-size copy (specks under ~12 px vanish) and grown back by
    ~36 px, so a rim, a thin antenna or a held prop next to the body stays.
    """
    from PIL import ImageFilter  # noqa: PLC0415

    alpha = img.getchannel("A")
    small = alpha.point(lambda v: 255 if v > 8 else 0).resize(
        (max(1, img.width // 4), max(1, img.height // 4)), Image.Resampling.BOX)
    small = small.point(lambda v: 255 if v > 64 else 0)
    kept = small.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(3))
    if not kept.getbbox():  # nothing survives (a tiny or wispy subject): leave it alone
        return img
    near = kept.filter(ImageFilter.MaxFilter(9)).resize(img.size, Image.Resampling.NEAREST)
    out = img.copy()
    out.putalpha(Image.composite(alpha, Image.new("L", img.size, 0), near))
    return out


def to_cutout(img: Image.Image) -> Image.Image:
    """A frame as RGBA: real transparency is kept, a screen paint is keyed, anything else stays opaque."""
    if img.mode == "RGBA":
        lo, _ = img.getchannel("A").getextrema()
        if lo < 250:
            return img
    screen = screen_of(img)
    if screen:
        level = float(np.median(_keyness(_border(img).astype("float32"), screen)))
        # No drop_shadow here: a teal body's own dark shading sits 5 degrees off a blue screen
        # (it cut holes in a robot's hips); the adaptive key already fades a dark screen shadow.
        return despeckle(key_screen(img, screen, level=level))
    colour = flat_chroma(img)
    if colour is not None:
        return despeckle(drop_shadow(img, key_flat(img, colour), np.asarray(colour)))
    return img.convert("RGBA")


def _shift(base: "np.ndarray", other: "np.ndarray", limit: float) -> tuple[int, int]:
    """(dy, dx) that best lays ``other`` over ``base`` — FFT cross-correlation of the masks."""
    fa = np.fft.rfft2(base - base.mean())
    fb = np.fft.rfft2(other - other.mean())
    corr = np.fft.irfft2(fa * np.conj(fb), s=base.shape)
    h, w = base.shape
    ly, lx = max(1, int(h * limit)), max(1, int(w * limit))
    # Only shifts within ±limit are plausible for a re-paint of the same framing.
    corr = np.roll(np.roll(corr, ly, axis=0), lx, axis=1)[: 2 * ly + 1, : 2 * lx + 1]
    dy, dx = np.unravel_index(int(np.argmax(corr)), corr.shape)
    return int(dy) - ly, int(dx) - lx


def align(frames: list[Image.Image], limit: float = 0.12) -> tuple[list[Image.Image], list[tuple[int, int]]]:
    """Translate every frame so its silhouette sits on the first one's. Returns frames + offsets."""
    _need_numpy()
    if not frames:
        return frames, []
    size = frames[0].size
    frames = [f if f.size == size else f.resize(size, Image.Resampling.LANCZOS) for f in frames]
    scale = 256.0 / max(size)
    small = (max(1, round(size[0] * scale)), max(1, round(size[1] * scale)))

    def mask(f: Image.Image) -> "np.ndarray":
        return np.asarray(f.getchannel("A").resize(small, Image.Resampling.BILINEAR), dtype="float32") / 255.0

    base = mask(frames[0])
    out, offsets = [frames[0]], [(0, 0)]
    for f in frames[1:]:
        dy, dx = _shift(base, mask(f), limit)
        dy, dx = round(dy / scale), round(dx / scale)
        if dy or dx:
            canvas = Image.new("RGBA", size, (0, 0, 0, 0))
            canvas.paste(f, (dx, dy))
            f = canvas
        out.append(f)
        offsets.append((dy, dx))
    return out, offsets


def union_crop(frames: list[Image.Image], pad: int = 8) -> list[Image.Image]:
    """Crop all frames to the union of their visible pixels, plus ``pad``."""
    boxes = [f.getchannel("A").point(lambda v: 255 if v > 8 else 0).getbbox() for f in frames]
    boxes = [b for b in boxes if b]
    if not boxes:
        raise LabError("every frame is empty after keying — was the background really flat green?")
    w, h = frames[0].size
    box = (max(0, min(b[0] for b in boxes) - pad), max(0, min(b[1] for b in boxes) - pad),
           min(w, max(b[2] for b in boxes) + pad), min(h, max(b[3] for b in boxes) + pad))
    return [f.crop(box) for f in frames]


def _parse_hex(value: str) -> tuple[int, int, int]:
    v = value.strip().lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    try:
        if len(v) != 6:
            raise ValueError
        return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)
    except ValueError as exc:
        raise LabError(f"--bg must be transparent, a #hex colour or an image file (got {value!r})") from exc


def compose(frames: list[Image.Image], bg: str) -> list[Image.Image]:
    """Put the frames on the background: ``transparent``, a ``#hex`` colour, or an image file."""
    if bg == "transparent":
        return frames
    w, h = frames[0].size
    path = Path(bg)
    if path.suffix and path.is_file():
        plate = open_rgb(path).convert("RGBA")
        # Cover the frame (like CSS background-size: cover), centred.
        s = max(w / plate.width, h / plate.height)
        plate = plate.resize((max(w, round(plate.width * s)), max(h, round(plate.height * s))), Image.Resampling.LANCZOS)
        left, top = (plate.width - w) // 2, (plate.height - h) // 2
        plate = plate.crop((left, top, left + w, top + h))
    else:
        plate = Image.new("RGBA", (w, h), (*_parse_hex(bg), 255))
    return [Image.alpha_composite(plate, f) for f in frames]


def fit_width(frames: list[Image.Image], width: int) -> list[Image.Image]:
    if width <= 0 or frames[0].width <= width:
        return frames
    h = max(1, round(frames[0].height * width / frames[0].width))
    return [f.resize((width, h), Image.Resampling.LANCZOS) for f in frames]


def _shared_palette(frames: list[Image.Image], colors: int, transparent: bool) -> Image.Image:
    """A ``colors``-entry palette image fitted to every frame's visible pixels."""
    rows = []
    for f in frames:
        rgb = np.asarray(f.convert("RGB")).reshape(-1, 3)
        if transparent:
            rgb = rgb[np.asarray(f.getchannel("A")).reshape(-1) >= 128]
        rows.append(rgb[:: max(1, len(rgb) // 200_000)])  # a sample is plenty to fit a palette
    pixels = np.concatenate(rows) if rows else np.zeros((1, 3), "uint8")
    if not len(pixels):
        pixels = np.zeros((1, 3), "uint8")
    strip = Image.fromarray(pixels.reshape(1, -1, 3).astype("uint8"), "RGB")
    return strip.quantize(colors=colors, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)


def encode(frames: list[Image.Image], durations: list[int], dst: Path, *, transparent: bool) -> Path:
    """Write a looping GIF (1-bit alpha) or animated WebP (full alpha)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.suffix.lower() == ".webp":
        frames[0].save(dst, save_all=True, append_images=frames[1:], duration=durations, loop=0,
                       quality=90, method=4, minimize_size=False)
        return dst
    # One palette for the whole loop: a palette per frame shifts the same colour from frame to
    # frame, and a still face shimmers. Built from the visible pixels of every distinct drawing.
    distinct = list({id(f): f for f in frames}.values())
    shared = _shared_palette(distinct, 255 if transparent else 256, transparent)
    pal: list[Image.Image] = []
    for f in frames:
        p = f.convert("RGB").quantize(palette=shared, dither=Image.Dither.NONE)
        if transparent:
            # GIF transparency is on/off: threshold the soft rim at half, reserve index 255.
            alpha = f.getchannel("A").point(lambda v: 255 if v >= 128 else 0)
            p.paste(255, mask=alpha.point(lambda v: 255 - v))
            p.info["transparency"] = 255
        pal.append(p)
    extra: dict[str, Any] = {"transparency": 255, "disposal": 2} if transparent else {}
    pal[0].save(dst, save_all=True, append_images=pal[1:], duration=durations, loop=0, optimize=False, **extra)
    return dst


def build(paints: dict[str, Image.Image], timeline: list[tuple[str, int]], dst: Path, *,
          bg: str = "transparent", width: int = 480) -> tuple[Path, tuple[int, int], list[str]]:
    """Paints (one per pose) → the animation file. Returns (path, size, notes)."""
    _need_numpy()
    if dst.suffix.lower() not in FORMATS:
        raise LabError(f"the output must end in {' or '.join(FORMATS)} (got {dst.name})")
    names = list(paints)
    cut = [to_cutout(paints[n]) for n in names]
    aligned, offsets = align(cut)
    notes = [f"{n}: moved {dx:+d},{dy:+d} px to line up with {names[0]}"
             for n, (dy, dx) in zip(names, offsets) if abs(dy) + abs(dx) >= 3]
    framed = fit_width(compose(union_crop(aligned), bg), width)
    by_name = dict(zip(names, framed))
    out = encode([by_name[n] for n, _ in timeline], [ms for _, ms in timeline], dst,
                 transparent=(bg == "transparent"))
    return out, framed[0].size, notes


# --------------------------------------------------------------------------- #
# frames on disk (the re-time-for-free path)
# --------------------------------------------------------------------------- #
def green_leak(img: Image.Image) -> float:
    """Share of the character's outline that keys out as holes — screen colour painted ON the character."""
    from PIL import ImageDraw, ImageOps  # noqa: PLC0415

    _need_numpy()
    solid = to_cutout(img).getchannel("A").point(lambda v: 255 if v > 128 else 0)
    outside = ImageOps.expand(solid, 1, 0)
    ImageDraw.floodfill(outside, (0, 0), 128)  # everything reachable from the border is background
    arr = np.asarray(outside)[1:-1, 1:-1]
    figure = int((arr != 128).sum())
    return float((arr == 0).sum()) / figure if figure else 0.0


def write_manifest(folder: Path, poses: dict[str, str], timeline: list[tuple[str, int]], **extra: Any) -> None:
    data = {"poses": poses, "timeline": [[n, ms] for n, ms in timeline], **extra}
    (folder / MANIFEST).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def read_frames(folder: Path) -> tuple[dict[str, Image.Image], list[tuple[str, int]] | None]:
    """Pose frames from a folder (``<pose>.png|webp|…``) and the saved timeline, if any."""
    if not folder.is_dir():
        raise LabError(f"--frames needs a folder of pose images: {folder}")
    exts = {".png", ".webp", ".jpg", ".jpeg", ".gif", ".bmp"}
    files = {p.stem: p for p in sorted(folder.iterdir()) if p.suffix.lower() in exts and p.stem != "master"}
    manifest = folder / MANIFEST
    timeline = None
    order = sorted(files)
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            timeline = [(str(n), int(ms)) for n, ms in data.get("timeline", [])] or None
            order = [p for p in data.get("poses", {}) if p in files] + [p for p in order if p not in data.get("poses", {})]
        except (ValueError, TypeError) as exc:
            raise LabError(f"{manifest.name} is not readable: {exc}") from exc
    if not files:
        raise LabError(f"no pose images in {folder}")
    return {n: open_rgb(files[n]) for n in order}, timeline


# --------------------------------------------------------------------------- #
# generation
# --------------------------------------------------------------------------- #
def _retrying(coro_factory, *, waits=(20, 40, 80)):
    """Re-run a provider call on 429 (rate limit) — never on 402 (no credit) or anything else."""
    import asyncio  # noqa: PLC0415

    async def go():
        for i, wait in enumerate((0, *waits)):
            if wait:
                await asyncio.sleep(wait)
            try:
                return await coro_factory()
            except Exception as exc:  # noqa: BLE001 - classified below, re-raised unless a 429
                if "429" not in str(exc) or i == len(waits):
                    raise
        raise AssertionError("unreachable")
    return go()


def _explain(exc: Exception) -> str:
    """One readable line for a provider failure (httpx appends a docs link to every status)."""
    text = " ".join(str(exc).split("For more information check:")[0].split()).rstrip(" .")
    if "402" in text or "insufficient credit" in text.lower():
        others = ", ".join(p for p in EDITORS)
        return f"{text} — the provider account has no credit left; top it up or pick another --provider ({others})"
    return text


def generate_paints(reference: Path, poses: dict[str, str], *, provider: str, folder: Path,
                    parallel: int = 2, log: list[str] | None = None,
                    screen: str = "green", retries: int = LEAK_RETRIES,
                    kontext_model: str | None = None) -> dict[str, Image.Image]:
    """One edit of ``reference`` per pose on a flat ``screen``, saved as ``<folder>/<pose>.png``.

    A paint that put the screen colour on the character is painted again (``retries`` times at
    most) and the cleanest one kept; every re-paint is billed and noted in ``log``.
    """
    import asyncio  # noqa: PLC0415

    from ...tools.image_generation import ImageGenerationConfig, ImageGenerator, ImageProvider  # noqa: PLC0415
    from .common import open_bytes  # noqa: PLC0415

    gen = ImageGenerator(ImageGenerationConfig.from_env())
    if kontext_model and getattr(gen, "config", None) is not None:
        gen.config.kontext_model = kontext_model
    gate = asyncio.Semaphore(max(1, parallel))
    folder.mkdir(parents=True, exist_ok=True)

    notes = log if log is not None else []

    async def one(name: str, text: str) -> tuple[str, Image.Image]:
        best: tuple[float, Image.Image] | None = None
        prompt = FRAME_PROMPT.format(pose=text, colour=screen, hex=SCREENS[screen])
        for attempt in range(1 + retries):
            async with gate:
                made = await _retrying(lambda: gen.edit(str(reference), prompt,
                                                        provider=ImageProvider(provider)))
            img = open_bytes(made).convert("RGB")
            # A paint whose background is no flat colour at all cannot be cut out: it would sit in
            # the loop as an opaque square, so it scores as the worst paint, not a clean one.
            leak = green_leak(img) if is_keyable(img) else 1.0
            if best is None or leak < best[0]:
                best = (leak, img)
            if leak <= LEAK_LIMIT:
                break
            what = (f"{screen} on the character ({leak:.1%} keyed out)" if leak < 1.0
                    else f"the background came back as no flat colour (asked for {screen})")
            notes.append(f"{name}: {what} — "
                         + ("painted again (billed)" if attempt < retries else "kept the cleanest try"))
        leak, img = best
        img.save(folder / f"{name}.png")
        return name, img

    async def go():
        try:
            done = await asyncio.gather(*(one(n, t) for n, t in poses.items()), return_exceptions=True)
        finally:
            await gen.close()
        failed = [(n, r) for n, r in zip(poses, done) if isinstance(r, BaseException)]
        if failed:
            kept = len(poses) - len(failed)
            reasons = list(dict.fromkeys(_explain(r) for _, r in failed))
            why = (reasons[0] if len(reasons) == 1
                   else "; ".join(f"{n}: {_explain(r)}" for n, r in failed))
            if not kept:
                _drop_if_empty(folder)
            which = "every pose" if not kept else f"{len(failed)} of {len(poses)} poses"
            raise LabError(f"{which} failed — {why}"
                           + (f"; the {kept} finished ones are kept in {folder}" if kept else ""))
        return dict(done)

    return run_async(go())


def _drop_if_empty(folder: Path) -> None:
    """Remove a frames folder this run created and left empty (nothing to re-time from)."""
    try:
        folder.rmdir()  # only succeeds when empty
    except OSError:
        pass


def generate_master(description: str, *, provider: str, folder: Path,
                    kontext_model: str | None = None) -> Path:
    from .common import generate_image, open_bytes  # noqa: PLC0415

    try:
        made = generate_image(prompt=MASTER_PROMPT.format(description=description.strip()),
                              provider=provider, allow_cloud=True, kontext_model=kontext_model)
    except LabError as exc:
        raise LabError(_explain(exc)) from exc
    if not made:
        raise LabError("the provider returned no image for the character")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "master.png"
    open_bytes(made[0]).convert("RGB").save(path)
    return path


def default_output(base: Path, label: str, ext: str = ".gif") -> Path:
    from .common import out_name  # noqa: PLC0415

    return out_name(base, None, label, ext)


def animate(*, description: str | None = None, reference: Path | None = None, frames: Path | None = None,
            preset: str | None = "talk", pose_specs: list[str] | None = None, timeline: str | None = None,
            ms: int = 140, bg: str = "transparent", width: int = 480, out: Path | None = None,
            provider: str = "kontext", dry_run: bool = False, allow_cloud: bool = False,
            ingest: bool = True, quality: str | None = None) -> AnimateResult:
    sources = [x for x in (description, reference, frames) if x]
    if len(sources) != 1:
        raise LabError("give exactly one of: a character description, --ref <image>, or --frames <folder>")
    if out is not None and out.suffix.lower() not in FORMATS:
        raise LabError(f"--out must end in {' or '.join(FORMATS)} (got {out.name})")

    # ── free path: assemble frames that already exist ──
    if frames is not None:
        # With frames on disk the folder decides the drawings; a preset only names what to paint.
        paints, saved = read_frames(frames)
        steps = (parse_timeline(timeline, list(paints), ms) if timeline
                 else saved or parse_timeline(None, list(paints), ms))
        missing = sorted({n for n, _ in steps} - set(paints))
        if missing:
            raise LabError(f"the timeline plays poses with no frame in {frames}: {', '.join(missing)}")
        # The first pose the loop plays is the one every other frame is aligned to.
        first = [n for n, _ in steps if n in paints]
        paints = {n: paints[n] for n in dict.fromkeys(first + list(paints))}
        dst = out or default_output(frames.parent / frames.name.removesuffix(".frames"), "animation")
        if dry_run:
            return AnimateResult(None, str(frames), list(paints), steps, None, 0, dry_run=True)
        path, size, notes = build(paints, steps, dst, bg=bg, width=width)
        return AnimateResult(str(path), str(frames), list(paints), steps, size, 0, notes=notes)

    # ── generated path ──
    if provider not in EDITORS:
        raise LabError(f"keeping one character across poses needs a reference-image model: "
                       f"--provider {' | '.join(EDITORS)}")
    if quality is not None and quality not in KONTEXT_QUALITY:
        raise LabError(f"--quality must be one of: {', '.join(KONTEXT_QUALITY)} (got {quality!r})")
    if quality is not None and provider != "kontext":
        raise LabError("--quality picks the FLUX Kontext model — it needs --provider kontext")
    # Without --quality the configured model stays (KONTEXT_MODEL / generate.kontext_model).
    kontext_model = KONTEXT_QUALITY[quality][0] if quality else None
    poses, steps = plan(preset, pose_specs or [], timeline, ms)
    if reference is not None and not reference.is_file():
        raise LabError(f"reference image not found: {reference}")
    if reference is not None:
        stem_src = reference
    else:
        # Beside the operator, not in the active space navig chdir'd into (a robot landed in
        # ~/.navig/spaces/company-space, 2026-12-13).
        from navig_generate._typed_path import resolve_user_path  # noqa: PLC0415

        stem_src = resolve_user_path(_slug(description or "character"))
    dst = out or default_output(stem_src, "animation")
    folder = dst.with_name(dst.stem + ".frames")
    billed = len(poses) + (1 if reference is None else 0)
    price = _price_per_edit(provider, quality)
    cost = round(billed * price, 2) if price is not None else None
    if dry_run:
        return AnimateResult(None, str(folder), list(poses), steps, None, billed, dry_run=True,
                             est_cost_usd=cost)
    if not allow_cloud:
        about = f", about ${cost:.2f}" if cost is not None else ""
        raise LabError(f"this makes {billed} billed image edits ({provider}{about}) — allow cloud processing")

    notes: list[str] = []
    if reference is None:
        reference = generate_master(description or "", provider=provider, folder=folder,
                                    kontext_model=kontext_model)
        notes.append(f"character master: {reference}")
    with Image.open(reference) as opened:  # keep a cut-out's alpha: it says where the character is
        ref_img = opened.convert("RGBA") if "A" in opened.getbands() else opened.convert("RGB")
    screen = choose_screen(ref_img)
    retries = LEAK_RETRIES
    if screen != "green":
        notes.append(f"screen: {screen} — the character carries green, a green screen would eat it")
    if screen_risk(ref_img, screen) > SCREEN_RISK:
        # The character itself is the screen colour: a re-paint inherits it and can't come out cleaner.
        retries = 0
        notes.append(f"the character carries {screen} too — no re-paints (they could not come out cleaner)")
    paints = generate_paints(reference, poses, provider=provider, folder=folder, log=notes,
                             screen=screen, retries=retries, kontext_model=kontext_model)
    billed += sum("painted again" in n for n in notes)
    if price is not None:
        cost = round(billed * price, 2)
    write_manifest(folder, poses, steps, reference=str(reference), provider=provider, preset=preset,
                   screen=screen, quality=quality)
    path, size, build_notes = build(paints, steps, dst, bg=bg, width=width)
    result = AnimateResult(str(path), str(folder), list(poses), steps, size, billed,
                           notes=notes + build_notes, est_cost_usd=cost)
    if ingest:
        result.ingested = ingest_output(path, provider=provider,
                                        prompt=f"animation ({preset or 'custom'}): {', '.join(poses)}")
    return result


def _price_per_edit(provider: str, quality: str | None) -> float | None:
    """List price of one kontext edit, or None when the model in use has no known price here."""
    if provider != "kontext":
        return None
    if quality:
        return KONTEXT_QUALITY[quality][1]
    import os  # noqa: PLC0415

    from ...tools.image_generation import _config_get  # noqa: PLC0415

    chosen = os.environ.get("KONTEXT_MODEL") or _config_get("generate.kontext_model")
    for model, price in KONTEXT_QUALITY.values():
        if not chosen or chosen == model:
            return price
    return None


def _slug(text: str) -> str:
    s = "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")
    return "-".join(p for p in s.split("-") if p)[:40] or "character"
