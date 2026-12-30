"""Cover art from the track itself: the music's key, tempo and spectrum set the brief.

The picture is derived from measurements, not vibes-as-text: the root pitch class picks the
hue family, the mode picks how deep, the spectral balance picks mood words (weighty low end,
airy top), and the tempo caps how busy the composition advice gets. That makes a set of
covers from one catalogue come out in a family — and the same track renders the same brief
every time (``--dry-run`` prints it without spending anything).

Default prompt asks for **no lettering** on purpose: generated type comes out garbled, and
a cover with broken words needs `generate fix-text` before anyone can use it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .common import LabError, ingest_output, open_bytes, out_name, provider_name, run_async, save

# hue anchors per chromatic root — a musical note, an artist's colour wheel (degrees HSL)
ROOT_HUE = {"C": 8, "C#": 20, "D": 40, "D#": 55, "E": 75, "F": 95, "F#": 145, "G": 175,
            "G#": 210, "A": 240, "A#": 275, "B": 315}


_SHARPS = list(ROOT_HUE)
_NATURAL = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


_HUES = ((15, "red"), (40, "orange"), (48, "amber"), (68, "yellow"), (90, "olive"), (150, "green"),
         (185, "teal"), (200, "cyan"), (250, "blue"), (270, "indigo"), (290, "violet"),
         (330, "magenta"), (350, "pink"), (360, "red"))


def colour_word(hex_colour: str) -> str:
    """'#2222C0' → 'deep blue': how an image model should hear a colour (it draws hex codes as text)."""
    import colorsys  # noqa: PLC0415

    h = hex_colour.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    hue, sat, val = colorsys.rgb_to_hsv(r, g, b)
    if val < 0.16:
        return "near-black"
    if sat < 0.15:
        return "off-white" if val > 0.85 else "grey" if val > 0.45 else "charcoal"
    deg = hue * 360
    name = next(word for top, word in _HUES if deg < top)
    if name == "yellow" and val < 0.65:
        name = "olive"
    shade = ("deep " if val < 0.42 else "pale " if val > 0.85 and sat < 0.55
             else "muted " if sat < 0.4 else "")
    return shade + name


def colour_words(palette: list[str]) -> list[str]:
    """Each colour's word once, in palette order."""
    return list(dict.fromkeys(colour_word(c) for c in palette))


def _sharp_name(root: str) -> str:
    """Any spelling of a root (``Db``, ``d♭``, ``E#``, ``Cb``) → its sharp name on the wheel.

    A flat used to fall through to C's hue: Db and Bb covers came out red.
    """
    text = root.strip().replace("♯", "#").replace("♭", "b")
    if not text or text[0].upper() not in _NATURAL:
        raise LabError(f"not a musical key root: {root!r}")
    pc = _NATURAL[text[0].upper()]
    for accidental in text[1:]:
        if accidental == "#":
            pc += 1
        elif accidental == "b":
            pc -= 1
        else:
            raise LabError(f"not a musical key root: {root!r}")
    return _SHARPS[pc % 12]


def _hsl(h: float, s: float, light: float) -> str:
    import colorsys  # noqa: PLC0415

    r, g, b = colorsys.hls_to_rgb((h % 360) / 360.0, light / 100.0, s / 100.0)
    return f"#{int(r * 255):02X}{int(g * 255):02X}{int(b * 255):02X}"


def palette_for(root: str, mode: str, bands: dict[str, float]) -> list[str]:
    hue = ROOT_HUE[_sharp_name(root)]
    minor = mode.lower().startswith("min")
    dark = 0.5 + 0.35 * float(bands.get("bass", 0.3))   # heavier bass → deeper fields
    sat = 42.0 if not minor else 55.0
    return [
        _hsl(hue, sat, 100 - dark * 100 * 0.6),   # anchor light
        _hsl(hue, sat + 15, 62 - dark * 25),      # mid
        _hsl(hue + (25 if minor else -20), sat - 10, 34 - dark * 12),  # deep
        _hsl(hue + 180, 18, 52),                  # complement, quiet
        "#101014" if dark > 0.6 else "#F4F2EC",   # ground
    ]


def mood_words(bands: dict[str, float], bpm: float) -> list[str]:
    words = []
    if bands.get("bass", 0.0) > 0.40:
        words.append("weighty low end")
    if bands.get("air", 0.0) > 0.14 or bands.get("presence", 0.0) > 0.30:
        words.append("airy, bright top")
    if bpm < 92:
        words.append("slow-burning")
    elif bpm > 128:
        words.append("high-energy")
    if bands.get("low_mid", 0.0) > 0.35:
        words.append("warm mids")
    return words or ["balanced"]


def build_brief(track: Path | str, *, extra: str = "", preset: str | None = None) -> dict[str, Any]:
    from ...media.tonality import profile  # noqa: PLC0415

    try:
        prof = profile(track)
    except Exception as exc:  # noqa: BLE001 - unreadable/unsupported audio
        raise LabError(f"could not analyse the track: {exc}") from exc
    bands = {k: float(v) for k, v in (prof.bands or {}).items()}
    palette = palette_for(prof.key.tonic, prof.key.mode, bands)
    moods = mood_words(bands, prof.bpm)
    params: dict[str, Any] = {}
    if preset:
        from navig.presets import catalog  # noqa: PLC0415

        p = catalog.get_preset(preset)
        if p is None:
            raise LabError(f"no such preset: {preset}")
        params = dict(p.params or {})
    # Described as a picture, never as numbers or a "cover": "A minor at 99.5 BPM", "album
    # cover" and even "no lettering" made a real model (Recraft, measured) draw a labelled
    # design board with the BPM and hex codes printed on it — a prompt that NAMES text gets text.
    feel = "brooding, melancholic" if prof.key.mode == "minor" else "bright, open"
    pace = "slow and still" if prof.bpm < 85 else "steady, rolling" if prof.bpm < 120 else "fast, urgent"
    clauses = [f"A single full-bleed square painting, edge to edge, one continuous scene; {feel} mood, "
               f"{pace} energy", ", ".join(moods)]
    if params.get("mood"):
        clauses.append(str(params["mood"]))
    if params.get("art_direction"):
        clauses.append(str(params["art_direction"]))
    if extra.strip():
        clauses.append(extra.strip())
    # The palette IS the derived part of the brief: without it in the prompt, the key never
    # reaches the picture and the colours shown in the brief are decoration. It goes in as
    # colour WORDS: given "#5959CE, #2222C0 …" the model drew those codes as swatch labels.
    clauses.append("painted in " + ", ".join(colour_words(palette)))
    return {
        "prompt": ". ".join(c for c in clauses if c),
        "palette": palette,
        "key": f"{prof.key.tonic} {prof.key.mode}",
        "bpm": round(prof.bpm, 1),
        "moods": moods,
        "preset": preset,
        "bands": {k: round(v, 3) for k, v in bands.items()},
    }


@dataclass
class CoverResult:
    track: str
    brief: dict[str, Any]
    outputs: list[str] = field(default_factory=list)
    ingested: int = 0
    dry_run: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


from dataclasses import asdict  # noqa: E402 - serialises the dataclass above


def cover(track: Path | str, *, extra: str = "", preset: str | None = None, n: int = 1,
          out_dir: Path | str | None = None, dry_run: bool = False, allow_cloud: bool = False,
          provider: str | None = None, ingest: bool = True) -> CoverResult:
    if not 1 <= n <= 4:
        raise LabError("1–4 covers per run")
    # Consent and the provider name are checked BEFORE the track is analysed: a refusal or a
    # typo should cost nothing, not a full audio analysis first.
    if not dry_run and not allow_cloud:
        raise LabError("generating cover art calls the image provider (billed) — allow cloud "
                       "processing, or use --dry-run to see the brief for free")
    from ...tools.image_generation import ImageProvider  # noqa: PLC0415

    chosen = None
    if provider:
        try:
            chosen = ImageProvider(provider)
        except ValueError as exc:
            valid = ", ".join(p.value for p in ImageProvider)
            raise LabError(f"unknown provider {provider!r} — one of: {valid}") from exc
    brief = build_brief(track, extra=extra, preset=preset)
    res = CoverResult(str(track), brief, dry_run=dry_run)
    if dry_run:
        return res  # the brief is free; only generating it is billed
    from ...tools.image_generation import ImageGenerationConfig, ImageGenerator  # noqa: PLC0415

    gen = ImageGenerator(ImageGenerationConfig.from_env())
    if chosen is not None:
        gen.config.provider = chosen

    async def go():
        try:
            return await gen.generate(brief["prompt"], n=n)
        finally:
            await gen.close()

    try:
        results = run_async(go())
    except LabError:
        raise
    except Exception as exc:  # noqa: BLE001 - provider/quota/auth in one honest line
        raise LabError(f"cover generation failed: {exc}") from exc
    for i, gi in enumerate(results, 1):
        try:
            picture = open_bytes(gi)
        except Exception as exc:  # noqa: BLE001 - one bad download must not lose the other covers
            res.notes.append(f"cover {i} of {len(results)} could not be read: {exc}")
            continue
        dst = out_name(track, out_dir, "cover" if len(results) == 1 else f"cover-{i}", ".png")
        save(picture, dst)
        res.outputs.append(str(dst))
        if ingest and ingest_output(dst, provider=provider_name(gi, "unknown"), prompt=brief["prompt"],
                                    model=getattr(gi, "model", None)):
            res.ingested += 1
    if not res.outputs:
        raise LabError("the provider returned no readable image — " + "; ".join(res.notes or ["nothing"]))
    return res
