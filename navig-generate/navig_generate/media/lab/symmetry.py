"""Symmetry: turn one photo into a mirrored, kaleidoscopic or endless picture. Local, free.

Every effect is a *map*: for each pixel of the new picture it says where in the photo to
look. Mirrors are folds of that lookup, so seams are continuous by construction, and any
position that leaves the photo is folded back into it: there are never empty corners.

Five dials are shared by all effects, so one photo gives many pictures:

``at``     the point of the photo that becomes the centre (0-1, 0-1)
``angle``  turns the part of the photo being looked at, not the finished symmetry
``zoom``   above 1 looks closer, below 1 takes in more
``slide``  moves the photo under the mirrors (-1 to 1)
``count``  segments, tiles, strips, rings or arms, depending on the effect

``vary`` draws those dials from a seed: the same seed always gives the same pictures.
"""

from __future__ import annotations

import math
import random
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFont

from .common import LabError, np, open_rgb, out_name

MAX_SIDE = 12000
DEFAULT_SIDE = 2400
_BAND = 256  # output rows sampled per work item: bounds memory, lets threads share the job
SIDES = ("left", "right", "top", "bottom",
         "top-left", "top-right", "bottom-left", "bottom-right")


@dataclass(frozen=True)
class Dials:
    at: tuple[float, float] = (0.5, 0.5)
    angle: float = 0.0
    zoom: float = 1.0
    slide: float = 0.0
    count: int | None = None  # None: the effect's own default
    side: str = "left"        # mirror / quad: the part of the photo that is kept

    def check(self) -> None:
        if not all(math.isfinite(v) for v in (*self.at, self.angle, self.zoom, self.slide)):
            raise LabError("dials must be ordinary numbers")
        if not (0 <= self.at[0] <= 1 and 0 <= self.at[1] <= 1):
            raise LabError("the centre must be inside the photo: two numbers from 0 to 1, e.g. 0.5,0.4")
        if not 0.1 <= self.zoom <= 20:
            raise LabError("zoom must be between 0.1 and 20")
        if not -1 <= self.slide <= 1:
            raise LabError("slide must be between -1 and 1")
        if self.side not in SIDES:
            raise LabError(f"side must be one of: {', '.join(SIDES)}")


@dataclass(frozen=True)
class Effect:
    id: str
    about: str
    fn: Callable[..., Any]
    count: int | None = None              # default count; None = the dial does nothing
    limits: tuple[int, int] = (1, 1)
    shape: str = "square"                 # default frame: "square" or "photo"


@dataclass
class SymmetryResult:
    source: str
    effect: str
    output: str
    width: int
    height: int
    dials: dict[str, Any]
    recipe: str = ""  # the options that make this picture again

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ── folds ─────────────────────────────────────────────────────────────


def _fold(v: Any, length: float) -> Any:
    """Bounce ``v`` between 0 and ``length``: a triangle wave, the mirror behind every effect."""
    m = np.mod(v, 2.0 * length)
    return length - np.abs(m - length)


def _polar(x: Any, y: Any) -> tuple[Any, Any]:
    """(radius, angle) with angle 0 pointing up, so folds are symmetric left to right."""
    return np.hypot(x, y), np.arctan2(x, -y)


def _wedge(theta: Any, count: int) -> Any:
    """Fold a full turn into one of ``count`` mirrored segments."""
    return _fold(theta, math.pi / count)


# ── maps: output (x, y), 1 = half the short side → photo offset in the same unit ──
# ``n`` is the count, ``s`` the slide, ``hw``/``hh`` the photo's own half size.


def _mirror(x, y, d, n, hw, hh):
    if d.side in ("left", "right"):
        u = np.abs(x)
        return (-u if d.side == "left" else u) + d.slide * hw, y
    if d.side in ("top", "bottom"):
        v = np.abs(y)
        return x, (-v if d.side == "top" else v) + d.slide * hh
    raise LabError("mirror keeps one side: left, right, top or bottom (use quad for a corner)")


def _kept(effect_id: str, side: str) -> str:
    """The side an effect really keeps: quad needs a corner, so an edge means its first corner."""
    corners = {"left": "top-left", "right": "top-right", "top": "top-left", "bottom": "bottom-left"}
    return corners.get(side, side) if effect_id == "quad" else side


def _quad(x, y, d, n, hw, hh):
    side = _kept("quad", d.side)
    u, v = np.abs(x), np.abs(y)
    return ((-u if side.endswith("left") else u) + d.slide * hw,
            (-v if side.startswith("top") else v) + d.slide * hh)


def _diagonal(x, y, d, n, hw, hh):
    # Fold over both diagonals: four triangles meet in the middle.
    ax, ay = np.abs(x), np.abs(y)
    return np.minimum(ax, ay), d.slide - np.maximum(ax, ay)


def _kaleido(x, y, d, n, hw, hh):
    r, t = _polar(x, y)
    t = _wedge(t, n)
    return r * np.sin(t) + d.slide * hw, -r * np.cos(t)


def _star(x, y, d, n, hw, hh):
    # The wedge's far edge is pushed out along each arm: a kaleidoscope with points.
    r, t = _polar(x, y)
    t = _wedge(t, n)
    rr = r * (1.0 + 0.3 * np.cos(t * n))
    return rr * np.sin(t) + d.slide * hw, -rr * np.cos(t)


def _hex(x, y, d, n, hw, hh):
    # Three mirrors in an equilateral triangle: the real toy, endless in every direction.
    # Worked out lying on its side, so that one of the mirrors stands upright.
    x, y = y, x
    side = 2.0 / n
    height = side * math.sqrt(3) / 2
    # Reduce to one lattice cell first, so the reflections below settle in a few rounds.
    row = np.round(y / (2 * height))
    y = y - row * 2 * height
    x = x - np.round(x / (3 * side)) * 3 * side
    s60, c60 = math.sqrt(3) / 2, 0.5
    inner = height / 3
    y = y - height * 2 / 3  # the cell's centre is a corner where six triangles meet, three of them mirrored
    normals = ((0.0, 1.0), (s60, -c60), (-s60, -c60))
    for _ in range(8):
        for nx, ny in normals:
            over = np.maximum(x * nx + y * ny - inner, 0.0)
            x, y = x - 2 * over * nx, y - 2 * over * ny
    return y + d.slide * hw, x


def _carpet(x, y, d, n, hw, hh):
    # Square tiles, each folded on both axes and the diagonal: eight-fold everywhere.
    cell = 1.0 / n
    u, v = _fold(x, cell), _fold(y, cell)
    return np.maximum(u, v) - cell / 2 + d.slide * hw, np.minimum(u, v) - cell / 2


def _tiles(x, y, d, n, hw, hh):
    # The whole photo as a tile, flipped at every edge.
    return _fold(np.abs(x) * n + d.slide * hw, 2 * hw) - hw, _fold(np.abs(y) * n, 2 * hh) - hh


def _slices(x, y, d, n, hw, hh):
    # Vertical strips slide further the further they are from the centre, and every other one flips.
    ax = np.abs(x)
    w = hw / n
    k = np.floor(ax / w)
    inside = ax - k * w
    inside = np.where(k % 2 == 1, w - inside, inside)
    step = d.slide if d.slide else 0.18
    return k * w + inside, y + k * step * hh


def _pinwheel(x, y, d, n, hw, hh):
    raise AssertionError("rendered by _render_pinwheel")  # needs two lookups per pixel


def _planet(x, y, d, n, hw, hh):
    # The ground curls into a ball, the sky goes outwards. Mirrored round, so there is no seam.
    r, t = _polar(x, y)
    u = _fold(t, math.pi / n) / (math.pi / n)
    return (u - 0.5) * 2 * hw + d.slide * hw, hh - np.power(r / 1.42, 0.75) * 2 * hh


def _tunnel(x, y, d, n, hw, hh):
    r, t = _polar(x, y)
    u = _fold(t, math.pi / n) / (math.pi / n)
    depth = np.log(np.maximum(r, 1e-4) / 1.42)
    return (u - 0.5) * 2 * hw, hh + depth * hh * 1.1 + d.slide * hh


def _rings(x, y, d, n, hw, hh):
    # Rings bounce in and out like water, inside a six-way kaleidoscope.
    r, t = _polar(x, y)
    t = _wedge(t, 6)
    rr = _fold(r + d.slide, 1.0 / n) * min(n, 3)
    return rr * np.sin(t), -rr * np.cos(t)


def _infinity(x, y, d, n, hw, hh):
    # The picture repeats inside itself, each copy smaller and mirrored, for ever.
    r, t = _polar(x, y)
    t = _wedge(t, n)
    span = math.log(3.2)
    level = _fold(np.log(np.maximum(r, 1e-5)) + (1 + d.slide) * span, span)
    rr = np.exp(level - span)
    return rr * np.sin(t), -rr * np.cos(t)


EFFECTS: dict[str, Effect] = {e.id: e for e in (
    Effect("mirror", "one side reflected onto the other", _mirror, shape="photo"),
    Effect("quad", "one corner reflected four ways", _quad, shape="photo"),
    Effect("diagonal", "four triangles meeting in the middle", _diagonal),
    Effect("kaleido", "a kaleidoscope around one point", _kaleido, 8, (2, 48)),
    Effect("star", "a kaleidoscope with pointed arms", _star, 6, (3, 48)),
    Effect("hex", "endless triangles, like the real toy", _hex, 2, (1, 12)),
    Effect("carpet", "square ornament, eight-fold in every tile", _carpet, 2, (1, 12)),
    Effect("tiles", "the whole photo tiled, flipped at each edge", _tiles, 2, (1, 12), "photo"),
    Effect("slices", "strips that slide away from the centre", _slices, 7, (2, 60), "photo"),
    Effect("pinwheel", "turns without mirroring, like a propeller", _pinwheel, 5, (2, 24)),
    Effect("planet", "a little planet with the ground in the middle", _planet, 2, (1, 12)),
    Effect("tunnel", "a tunnel that pulls the photo inwards", _tunnel, 3, (1, 24)),
    Effect("rings", "rings bouncing outwards like water", _rings, 3, (1, 16)),
    Effect("infinity", "the picture inside itself, for ever", _infinity, 6, (2, 32)),
)}


# ── sampling ──────────────────────────────────────────────────────────


def _look(src: Any, px: Any, py: Any) -> Any:
    """Bilinear lookup at pixel-centre coordinates; anything outside is folded back in."""
    h, w = src.shape[:2]
    fx = np.clip(_fold(px, w) - 0.5, 0, w - 1).astype("float32")
    fy = np.clip(_fold(py, h) - 0.5, 0, h - 1).astype("float32")
    x0, y0 = fx.astype("int32"), fy.astype("int32")
    x1, y1 = np.minimum(x0 + 1, w - 1), np.minimum(y0 + 1, h - 1)
    tx, ty = (fx - x0)[..., None], (fy - y0)[..., None]
    top = src[y0, x0] * (1 - tx) + src[y0, x1] * tx
    low = src[y1, x0] * (1 - tx) + src[y1, x1] * tx
    return top * (1 - ty) + low * ty


def _frame(img: Image.Image, effect: Effect, size: int | None, shape: str | None) -> tuple[int, int]:
    """Output (width, height). Even numbers, so a mirror axis falls between two pixels."""
    w, h = img.size
    kind = (shape or effect.shape).strip().lower()
    if kind == "square":
        ratio = 1.0
    elif kind == "photo":
        ratio = w / h
    else:
        try:
            a, b = (float(v) for v in kind.replace("x", ":").split(":"))
            ratio = a / b
        except (ValueError, ZeroDivisionError):
            ratio = 0.0
        if not 0.1 <= ratio <= 10:
            raise LabError(f"shape must be square, photo or a ratio like 16:9 — not {shape!r}")
    side = size if size is not None else min(DEFAULT_SIDE, max(w, h))
    if size is not None and not 64 <= size <= MAX_SIDE:
        raise LabError(f"size must be between 64 and {MAX_SIDE} pixels")
    ow, oh = (side, side / ratio) if ratio >= 1 else (side * ratio, side)
    return max(2, round(ow / 2) * 2), max(2, round(oh / 2) * 2)


def _count(effect: Effect, dials: Dials) -> int:
    if effect.count is None:
        return 1
    n = effect.count if dials.count is None else dials.count
    lo, hi = effect.limits
    if not lo <= n <= hi:
        raise LabError(f"{effect.id}: count must be between {lo} and {hi}")
    return n


def render(img: Image.Image, effect_id: str, dials: Dials | None = None, *, size: int | None = None,
           shape: str | None = None, smooth: int = 2) -> Image.Image:
    """The photo through one effect. ``smooth`` × ``smooth`` samples per pixel."""
    effect = EFFECTS.get(effect_id)
    if effect is None:
        raise LabError(f"give an effect that exists: {', '.join(EFFECTS)}")
    d = dials or Dials()
    d.check()
    n = _count(effect, d)
    ow, oh = _frame(img, effect, size, shape)
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGB")

    # A photo far larger than the picture would shimmer: shrink it properly first.
    pw, ph = img.size
    keep = max(ow, oh) * max(1.0, d.zoom) * 1.5 / max(pw, ph)
    if keep < 1:
        img = img.resize((max(2, round(pw * keep)), max(2, round(ph * keep))), Image.Resampling.LANCZOS)
        pw, ph = img.size
    alpha = img.mode == "RGBA"
    src = np.asarray(img, dtype="float32")
    if alpha:  # blend premultiplied, or the colour hidden under clear pixels bleeds in
        src = src.copy()
        src[..., :3] *= src[..., 3:] / 255.0

    # Units: 1 = half the short side, of the picture and of the photo. A picture wider than
    # the photo is scaled to be covered, so "photo" shape at default dials is the photo itself.
    unit_out, unit_src = min(ow, oh) / 2.0, min(pw, ph) / 2.0
    hw, hh = pw / 2.0 / unit_src, ph / 2.0 / unit_src
    cx, cy = d.at[0] * pw, d.at[1] * ph
    ca, sa = math.cos(math.radians(d.angle)), math.sin(math.radians(d.angle))
    steps = [(i + 0.5) / smooth for i in range(smooth)]

    def photo_xy(u: Any, v: Any) -> tuple[Any, Any]:
        u, v = u / d.zoom * unit_src, v / d.zoom * unit_src
        return cx + u * ca - v * sa, cy + u * sa + v * ca

    def band(y0: int) -> tuple[int, Any]:
        rows = np.arange(y0, min(oh, y0 + _BAND), dtype="float64")
        cols = np.arange(ow, dtype="float64")
        total: Any = 0.0
        for sy in steps:
            for sx in steps:
                x = np.broadcast_to((cols + sx - ow / 2.0) / unit_out, (len(rows), ow))
                y = np.broadcast_to(((rows + sy - oh / 2.0) / unit_out)[:, None], (len(rows), ow))
                if effect.id == "pinwheel":
                    total = total + _pinwheel_look(src, x, y, d, n, hw, photo_xy)
                else:
                    total = total + _look(src, *photo_xy(*effect.fn(x, y, d, n, hw, hh)))
        got = total / (smooth * smooth)
        if alpha:
            got[..., :3] /= np.maximum(got[..., 3:], 1e-3) / 255.0
        return y0, np.clip(np.rint(got), 0, 255).astype("uint8")

    out = np.empty((oh, ow, src.shape[2]), dtype="uint8")
    with ThreadPoolExecutor(max_workers=4) as pool:
        for y0, rows in pool.map(band, range(0, oh, _BAND)):
            out[y0:y0 + rows.shape[0]] = rows
    return Image.fromarray(out, "RGBA" if alpha else "RGB")


def _pinwheel_look(src: Any, x: Any, y: Any, d: Dials, n: int, hw: float, photo_xy: Callable) -> Any:
    """Rotation only: each arm fades into the next, because there is no mirror to hide the seam."""
    r, t = _polar(x, y)
    arm = 2 * math.pi / n
    u = np.mod(t + r * 0.6, arm)  # the arms lean with the radius, so they read as turning
    fade = np.clip(u / (arm * 0.35), 0, 1)[..., None]
    fade = fade * fade * (3 - 2 * fade)

    def arm_at(angle: Any) -> Any:
        return _look(src, *photo_xy(r * np.sin(angle) + d.slide * hw, -r * np.cos(angle)))

    return arm_at(u) * fade + arm_at(u + arm) * (1 - fade)


# ── variations ────────────────────────────────────────────────────────


def vary(effect_id: str, base: Dials, number: int, seed: int) -> list[Dials]:
    """``number`` sets of dials around ``base``. The first is always ``base`` itself."""
    effect = EFFECTS[effect_id]
    rng = random.Random(f"{seed}:{effect_id}")
    out = [base]
    if effect_id in ("mirror", "quad"):
        # The other sides of the same photo come first, then the sliding axis.
        sides = SIDES[:4] if effect_id == "mirror" else SIDES[4:]
        out += [replace(base, side=s) for s in sides if s != _kept(effect_id, base.side)]
    while len(out) < number:
        d = replace(base, at=(round(rng.uniform(0.2, 0.8), 3), round(rng.uniform(0.2, 0.8), 3)))
        if effect_id in ("mirror", "quad"):
            # Move the axis, never tilt the horizon.
            d = replace(d, at=base.at, side=out[len(out) % 4].side,
                        slide=round(rng.choice((-1, 1)) * rng.uniform(0.1, 0.5), 3))
        elif effect_id in ("planet", "tunnel", "tiles"):
            d = replace(d, at=base.at, slide=round(rng.uniform(-0.6, 0.6), 3))
        elif effect_id == "slices":
            d = replace(d, at=(d.at[0], base.at[1]), slide=round(rng.choice((-1, 1)) * rng.uniform(0.05, 0.4), 3))
        else:
            d = replace(d, angle=round(rng.uniform(0, 360), 1), zoom=round(base.zoom * rng.uniform(0.8, 1.9), 2))
        if effect.count is not None and base.count is None:
            lo, hi = effect.limits
            d = replace(d, count=min(hi, max(lo, round(effect.count * rng.uniform(0.6, 1.8)))))
        out.append(d)
    return out[:number]


# ── files ─────────────────────────────────────────────────────────────


def _recipe(effect_id: str, used: dict[str, Any]) -> str:
    """Command options for these dials, leaving out the ones at their default."""
    parts = [f"-e {effect_id}"]
    if effect_id in ("mirror", "quad"):
        parts.append(f"--side {used['side']}")
    if used["count"] and used["count"] != EFFECTS[effect_id].count:
        parts.append(f"-c {used['count']}")
    if tuple(used["at"]) != (0.5, 0.5):
        parts.append(f"--at {used['at'][0]:g},{used['at'][1]:g}")
    parts += [f"--{k} {used[k]:g}" for k, plain in (("slide", 0), ("angle", 0), ("zoom", 1)) if used[k] != plain]
    return " ".join(parts)


def _open(src: Path) -> tuple[Image.Image, bytes | None]:
    """The upright photo and its colour profile. HEIC opens when pillow-heif is installed."""
    if src.suffix.lower() in (".heic", ".heif"):
        try:
            import pillow_heif  # noqa: PLC0415
        except ImportError as exc:
            raise LabError(f"{src.name} is an iPhone HEIC photo: pip install pillow-heif") from exc
        pillow_heif.register_heif_opener()
    img = open_rgb(src)
    if min(img.size) < 16:
        raise LabError(f"{src.name} is too small ({img.width}×{img.height})")
    return img, img.info.get("icc_profile")


def _write(img: Image.Image, dst: Path, profile: bytes | None) -> None:
    # The colour profile travels (iPhone photos are Display P3 and turn dull without it).
    # The rest of the EXIF does not: a picture made to be shown should not carry GPS.
    extra: dict[str, Any] = {"icc_profile": profile} if profile else {}
    if dst.suffix == ".jpg":
        extra.update(quality=95, subsampling=0)
    img.save(dst, **extra)


def symmetry(src: Path, effects: list[str], *, dials: Dials | None = None, variants: int = 1, seed: int = 1,
             size: int | None = None, shape: str | None = None, out_dir: Path | None = None,
             png: bool = False) -> list[SymmetryResult]:
    """Write one new file per effect and variant. The photo itself is only read."""
    unknown = [e for e in effects if e not in EFFECTS]
    if unknown:
        raise LabError(f"give effects that exist, not {', '.join(unknown)}: {', '.join(EFFECTS)}")
    if not 1 <= variants <= 50:
        raise LabError("variants must be between 1 and 50")
    base = dials or Dials()
    img, profile = _open(src)
    ext = ".png" if png or img.mode == "RGBA" else ".jpg"
    done: list[SymmetryResult] = []
    for effect_id in effects:
        for d in vary(effect_id, base, variants, seed):
            made = render(img, effect_id, d, size=size, shape=shape)
            dst = out_name(src, out_dir, effect_id, ext)
            _write(made, dst, profile)
            used = {**asdict(d), "count": _count(EFFECTS[effect_id], d) if EFFECTS[effect_id].count else None,
                    "side": _kept(effect_id, d.side)}
            done.append(SymmetryResult(str(src), effect_id, str(dst), made.width, made.height, used,
                                       _recipe(effect_id, used)))
    return done


def sheet(results: list[SymmetryResult], dst: Path, *, cell: int = 420, columns: int = 4) -> str:
    """Every result on one page, with its file name and the options that make it again."""
    if not results:
        raise LabError("nothing to put on the sheet")
    columns = min(columns, len(results))
    rows = math.ceil(len(results) / columns)
    pad, label = 12, 44
    page = Image.new("RGB", (columns * (cell + pad) + pad, rows * (cell + label + pad) + pad), (18, 18, 20))
    draw = ImageDraw.Draw(page)
    font, small = ImageFont.load_default(size=15), ImageFont.load_default(size=12)
    for i, res in enumerate(results):
        x, y = pad + i % columns * (cell + pad), pad + i // columns * (cell + label + pad)
        with Image.open(res.output) as im:
            thumb = im.convert("RGB")
        thumb.thumbnail((cell, cell), Image.Resampling.LANCZOS)
        page.paste(thumb, (x + (cell - thumb.width) // 2, y + (cell - thumb.height) // 2))
        name = Path(res.output).stem
        while len(name) > 4 and draw.textlength(name, font=font) > cell:
            name = "…" + name[2:]
        draw.text((x + 2, y + cell + 4), name, font=font, fill=(205, 205, 210))
        draw.text((x + 2, y + cell + 23), res.recipe, font=small, fill=(140, 140, 150))
    dst.parent.mkdir(parents=True, exist_ok=True)
    page.save(dst, quality=90)
    return str(dst)
