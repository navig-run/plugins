"""Image Lab: the ten `navig generate …` verbs.

Synthetic fixtures, fake providers (no network), real local engines (Pillow, Tesseract,
ExifTool, the ONNX upscaler) where they are the thing under test. Consent gates are
asserted at unit and CLI level: nothing billed may run without `--allow-cloud`.
"""

from __future__ import annotations

import base64
import io
import json
import wave
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

pytest.importorskip("PIL")
pytest.importorskip("numpy")
needs_ffmpeg = pytest.mark.skipif(__import__("shutil").which("ffmpeg") is None,
                                  reason="the track analysis runs through ffmpeg")
SR = 44100


# ── fixtures ──────────────────────────────────────────────────────────
def _photo(path: Path, size: tuple[int, int] = (480, 320)) -> Path:
    base = np.tile(np.linspace(40, 220, size[0], dtype="uint8"), (size[1], 1))
    img = Image.fromarray(np.dstack([base, base // 2, base // 3 + 20]).astype("uint8"))
    ImageDraw.Draw(img).ellipse((160, 90, 320, 230), fill=(240, 90, 40))
    img.save(path)
    return path


def _sign(path: Path, text: str = "OPFN 24H") -> Path:
    img = Image.new("RGB", (760, 240), (236, 232, 222))
    from PIL import ImageFont

    ImageDraw.Draw(img).text((40, 90), text, font=ImageFont.load_default(size=54), fill=(30, 30, 30))
    img.save(path)
    return path


def _mask_for(path: Path) -> Path:
    """White where the photo's ellipse (the 'object') is."""
    img = Image.open(path).convert("RGB")
    m = Image.new("L", img.size, 0)
    ImageDraw.Draw(m).ellipse((160, 90, 320, 230), fill=255)
    out = path.with_name(path.stem + "-mask.png")
    m.save(out)
    return out


def _png_bytes(size: tuple[int, int], color=(10, 120, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _cutout_rgba(size: tuple[int, int], source: Path | None = None) -> Image.Image:
    """A synthetic cut-out: opaque over the product, transparent around it.

    With ``source`` it keeps the pixels it covers — what a real remove-background result
    does for the product, and what lets these tests check the product-pixel proofs.
    """
    if source is not None:
        mask = Image.new("L", size, 0)
        ImageDraw.Draw(mask).ellipse((140, 60, 340, 260), fill=255)
        img = Image.open(source).convert("RGB").convert("RGBA")
        img.putalpha(mask)
        return img
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(img).ellipse((140, 60, 340, 260), fill=(240, 90, 40, 255))
    return img


def _track(path: Path, bars: int = 4, bpm: float = 100.0) -> Path:
    beat = 60 / bpm
    n = int(bars * 4 * beat * SR)
    t = np.arange(n) / SR
    x = sum(np.sin(2 * np.pi * f * t) for f in (220.0, 261.6, 329.6)) * 0.5
    for k in range(bars * 4):                      # a hit per beat: what a tracker locks onto
        a = int(k * beat * SR)
        hit_t = np.arange(int(0.12 * SR)) / SR
        hit = np.sin(2 * np.pi * (55 + 160 * np.exp(-hit_t * 25)) * hit_t) * np.exp(-hit_t * 14)
        x[a:a + len(hit)] += 0.9 * hit[: max(0, n - a)]
    x = 0.6 * x / np.abs(x).max()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return path


def _fake_generated(size=(480, 320), color=(10, 120, 90), noise: float = 0.0, seed: int = 7):
    """A GeneratedImage-shaped object carrying real PNG bytes (b64) with optional noise."""
    rng = np.random.default_rng(seed)
    arr = np.zeros((size[1], size[0], 3), dtype="uint8")
    arr[:] = color
    if noise:
        arr = np.clip(arr.astype("int16") + rng.integers(-int(noise * 255), int(noise * 255), arr.shape), 0, 255)
        arr = arr.astype("uint8")
    buf = io.BytesIO()
    Image.fromarray(arr, "RGB").save(buf, format="PNG")

    class Fake:
        provider = type("P", (), {"value": "fake"})()
        model = "fake-model"
        b64_data = base64.b64encode(buf.getvalue()).decode("ascii")
        url = None
        local_path = None
    return Fake()


# ── restore (local engine, pinned model) ──────────────────────────────
def test_restore_upscales_reports_detail_and_keeps_the_source(tmp_path):
    from navig_generate.media.lab.restore import restore

    src = _photo(tmp_path / "p.png", (160, 110))
    res = restore(src, out_dir=tmp_path)
    out = Image.open(res.output)
    assert out.size == (640, 440)                              # 4x
    assert src.exists() and res.output != str(src)             # source untouched
    assert res.invented_pct >= 0.0
    assert Path(res.heatmap).exists()
    assert any("Real-ESRGAN" in n for n in res.notes)


def test_restore_refuses_a_larger_than_we_can_handle(tmp_path):
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.restore import restore

    src = _photo(tmp_path / "big.png", (500, 500))
    with pytest.raises(LabError, match="larger than"):
        restore(src, max_side=200)


# ── look-check ────────────────────────────────────────────────────────
def test_look_check_scores_and_moves_toward_the_palette(tmp_path):
    from navig_generate.media.lab.look import look_check

    src = _photo(tmp_path / "warm.png")
    fail = look_check([src], palette=["#001122", "#003344", "#002211"], tolerance=5)
    assert not fail.ok and fail.entries[0].de > 5
    good = look_check([src], palette=["#E8B07A", "#C25A2A", "#4A3524"], tolerance=60, apply=True,
                      out_dir=tmp_path)
    assert good.entries[0].output and Path(good.entries[0].output).exists()
    moved = look_check([good.entries[0].output], palette=["#E8B07A", "#C25A2A", "#4A3524"], tolerance=60)
    assert moved.entries[0].de <= fail.entries[0].de


def test_look_check_needs_a_palette(tmp_path):
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.look import look_check

    with pytest.raises(LabError, match="give the wanted colours"):
        look_check([_photo(tmp_path / "p.png")])


# ── sizes ─────────────────────────────────────────────────────────────
def test_sizes_crops_every_target_and_reports_the_focus(tmp_path, monkeypatch):
    from navig_generate.media.lab import sizes as sizes_mod
    from navig_generate.media.lab.sizes import PLATFORM_SIZES, sizes

    src = _photo(tmp_path / "wide.png", (640, 360))
    monkeypatch.setattr(sizes_mod, "face_boxes", lambda img: [(100, 80, 60, 60)])
    res = sizes(src, targets=["og", "tiktok"], out_dir=tmp_path)
    assert [(o.width, o.height) for o in res.outputs] == [PLATFORM_SIZES["og"], PLATFORM_SIZES["tiktok"]]
    assert res.outputs[0].focus == "1 face(s)" and not any("face" in n for n in res.notes)
    assert any("enlarged" in n and "tiktok" in n for n in res.notes)   # 360 px tall → 1920 is 5×
    monkeypatch.setattr(sizes_mod, "face_boxes", lambda img: [])
    res2 = sizes(src, targets=["og"], out_dir=tmp_path, sheet=False)
    assert res2.outputs[0].focus == "salience" and res2.notes and "no face found" in res2.notes[0]
    monkeypatch.setattr(sizes_mod, "face_boxes", lambda img: None)
    res3 = sizes(src, targets=["og"], out_dir=tmp_path, sheet=False)
    assert "no face detector" in res3.notes[0]


def test_saliency_on_a_tall_strip_stays_small_and_finds_the_spot():
    # A 3×900 strip used to become a 160×48000 salience map and ask numpy for 96 GiB.
    from navig_generate.media.lab.sizes import saliency_focus

    a = np.full((900, 3, 3), 128, dtype="uint8")
    a[600:640] = 255  # the one bright band, two-thirds down
    x, y = saliency_focus(Image.fromarray(a, "RGB"))
    assert 0.0 <= x <= 1.0 and 0.55 < y < 0.80


def test_sizes_unknown_platform_is_named(tmp_path):
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.sizes import sizes

    with pytest.raises(LabError, match="unknown platform"):
        sizes(_photo(tmp_path / "p.png"), targets=["myspace"])


# ── fix-text ──────────────────────────────────────────────────────────
def _needs_ocr():
    """Skip, naming why, on a machine without the OCR engine (a CI runner)."""
    from navig.core import ocr as core_ocr

    reason = core_ocr.ocr_unavailable_reason()
    if reason:
        pytest.skip(f"needs OCR: {reason}")


def test_fix_text_reads_before_writes_and_reads_back_after(tmp_path):
    _needs_ocr()
    from navig_generate.media.lab.fixtext import fix_text

    src = _sign(tmp_path / "sign.png", "OPFN 24H WALING")
    res = fix_text(src, "OPEN 24H", out_dir=tmp_path)
    assert "OPFN" in res.before
    assert res.expected_seen is True
    assert "open 24h" in res.after.lower()
    assert Path(res.output).exists() and src.exists()
    assert res.notes  # tells which OCR language could read it back


def test_fix_text_refuses_empty_and_out_of_range_line(tmp_path):
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.fixtext import fix_text

    src = _sign(tmp_path / "s.png")
    with pytest.raises(LabError, match="give the text"):
        fix_text(src, "   ")
    _needs_ocr()  # the line-range check below reads the image first
    with pytest.raises(LabError, match="--line"):
        fix_text(src, "OPEN 24H", line=9)


# ── stamp ─────────────────────────────────────────────────────────────
def _read_tags(path: Path) -> dict[str, str]:
    from navig_generate.media.lab.stamp import _read

    return _read(path)


def test_stamp_writes_provenance_and_verifies_it(tmp_path):
    if __import__("shutil").which("exiftool") is None:
        pytest.skip("needs the exiftool binary")
    from navig_generate.media.lab.stamp import AI_SOURCE, stamp

    src = _photo(tmp_path / "gen.png")
    res = stamp([src], alt="A product on a gradient", provider="openai", prompt="make it pop")
    assert res.ok, res.to_dict()
    got = _read_tags(src)
    assert got["DigitalSourceType"] == AI_SOURCE
    assert "provider=openai" in got["Comment"] and "prompt-sha256=" in got["Comment"]
    assert got["Software"] == "navig" and "gradient" in got["Description"]
    assert "not a cryptographic signature" in res.note


def test_stamp_stores_non_ascii_alt_note_and_paths_exactly(tmp_path):
    """Windows argv went through the ANSI code page: 'Café Жар' was written as 'Cafe ???'."""
    if __import__("shutil").which("exiftool") is None:
        pytest.skip("needs the exiftool binary")
    from navig_generate.media.lab.stamp import stamp

    alt = "École ouverte 24 h — ЖУРНАЛ"
    for name in ("gen2.png", "фото é.jpg"):
        src = tmp_path / name
        Image.open(_photo(tmp_path / "base.png")).convert("RGB").save(src)
        res = stamp([src], alt="  " + alt + "\n", note="Café Жар", provider="openai")
        assert res.ok, res.to_dict()
        got = _read_tags(src)
        assert got["Description"] == alt
        assert got["Comment"].startswith("navig: Café Жар; provider=openai")
        assert not Path(str(src) + ".alt.txt").exists()


def test_stamp_labels_formats_without_a_native_comment(tmp_path):
    """WebP and TIFF have no comment exiftool can write: the write exited 0, Comment read back
    empty, and every WebP stamp was reported failed. The provenance line also goes to XMP."""
    if __import__("shutil").which("exiftool") is None:
        pytest.skip("needs the exiftool binary")
    from navig_generate.media.lab.stamp import AI_SOURCE, stamp

    for name in ("gen.webp", "gen.tif"):
        src = tmp_path / name
        Image.open(_photo(tmp_path / "base.png")).convert("RGB").save(src)
        res = stamp([src], alt="A sunset", provider="gemini", prompt="sunset")
        assert res.ok, res.to_dict()
        got = _read_tags(src)
        assert got["DigitalSourceType"] == AI_SOURCE
        assert got["Comment"].startswith("navig: AI-generated; provider=gemini")


def test_stamp_a_file_exiftool_refuses_gives_its_reason_and_no_sidecar(tmp_path):
    """A file exiftool cannot write at all got three tag names, a misleading "Description not
    stored as given" and a stray ``.alt.txt`` beside it (even beside a .txt)."""
    if __import__("shutil").which("exiftool") is None:
        pytest.skip("needs the exiftool binary")
    from navig_generate.media.lab.stamp import stamp

    notes = tmp_path / "notes.txt"
    notes.write_text("hi")
    fake = tmp_path / "fake.jpg"
    Image.open(_photo(tmp_path / "base.png")).save(fake, format="PNG")  # a PNG named .jpg
    res = stamp([notes, fake], alt="A sunset")
    assert not res.ok
    for e in res.entries:
        assert len(e.failed) == 1 and "rror" in e.failed[0], e.failed
    assert not list(tmp_path.glob("*.alt.txt"))


def test_stamp_without_exiftool_says_why(tmp_path, monkeypatch):
    from navig_generate.media.lab import stamp as stamp_mod
    from navig_generate.media.lab.common import LabError

    def missing():
        raise LabError("exiftool is not on PATH — metadata stamps need it")

    monkeypatch.setattr(stamp_mod, "_exe", missing)
    with pytest.raises(LabError, match="exiftool is not on PATH"):
        stamp_mod.stamp([_photo(tmp_path / "p.png")])


# ── consent gates (unit level: no provider call may even start) ───────
def test_cloud_features_refuse_without_consent(tmp_path):
    from navig_generate.media.lab.bgswap import bg_swap
    from navig_generate.media.lab.character import character
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.productset import product_set
    from navig_generate.media.lab.remove import remove_object

    src = _photo(tmp_path / "p.png")
    mask = _mask_for(src)
    with pytest.raises(LabError, match="allow cloud"):
        remove_object(src, mask, "empty background")
    with pytest.raises(LabError, match="allow cloud"):
        bg_swap(src, bg_prompt="rainy alley")
    with pytest.raises(LabError, match="allow cloud"):
        product_set(src, ["marble counter"])
    with pytest.raises(LabError, match="allow cloud"):
        character("Kai in a diner", [src])


# ── remove: the outside-must-not-change proof ─────────────────────────
def test_remove_forces_the_original_outside_the_mask(tmp_path, monkeypatch):
    from navig_generate.media.lab import remove as remove_mod

    src = _photo(tmp_path / "p.png")
    mask = _mask_for(src)

    class Gen:
        async def edit(self, image_path, prompt, mask_path=None):
            assert Path(mask_path).exists()      # the provider got a real mask file
            return _fake_generated(color=(10, 120, 90), noise=0.4, seed=3)  # model: touches everything

        async def close(self):
            return None

    # remove_object imports ImageGenerator inside the function — patch where it comes from
    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Gen())
    res = remove_mod.remove_object(src, mask, "empty pavement", out_dir=tmp_path, allow_cloud=True)
    assert res.outside_unchanged is True
    assert res.raw_changes_outside_pct > 1.0      # the noisy model DID touch the outside…
    out = np.asarray(Image.open(res.output).convert("RGB"), dtype="uint8")
    src_px = np.asarray(Image.open(src).convert("RGB"), dtype="uint8")
    # the module's own contract: outside ITS replacement area (grown + feathered) — its own helper
    area = np.asarray(remove_mod._replacement_area(Image.open(mask), src_px.shape[1::-1]),
                      dtype="uint8") < 128
    assert (out[area] == src_px[area]).all()      # …and it was put back, byte for byte


def test_remove_needs_a_real_prompt_and_an_existing_mask(tmp_path):
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.remove import remove_object

    src = _photo(tmp_path / "p.png")
    mask = _mask_for(src)
    with pytest.raises(LabError, match="say what should be there instead"):
        remove_object(src, mask, "   ", allow_cloud=True)
    with pytest.raises(LabError, match="mask not found"):
        remove_object(src, tmp_path / "nope.png", "sky", allow_cloud=True)


# ── bg-swap ───────────────────────────────────────────────────────────
def test_bg_swap_keeps_the_subject_identical(tmp_path, monkeypatch):
    from navig_generate.media.lab import bgswap

    src = _photo(tmp_path / "p.png")
    back = tmp_path / "back.png"
    Image.new("RGB", (480, 320), (20, 60, 160)).save(back)

    class Gen:
        async def remove_background(self, image_path):
            cut = _cutout_rgba((480, 320), source=src)
            buf = io.BytesIO()
            cut.save(buf, format="PNG")

            class R:
                b64_data = base64.b64encode(buf.getvalue()).decode("ascii")
                url = None
                local_path = None
            return R()

        async def close(self):
            return None

    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Gen())
    res = bgswap.bg_swap(src, bg_image=back, allow_cloud=True, out_dir=tmp_path)
    assert res.subject_identical is True and res.matte == "recraft"
    assert res.output and Path(res.output).exists()


def test_bg_swap_match_light_is_explicit_about_not_proving_identity(tmp_path, monkeypatch):
    from navig_generate.media.lab import bgswap

    src = _photo(tmp_path / "p.png")
    back = tmp_path / "back.png"
    Image.new("RGB", (480, 320), (230, 235, 240)).save(back)  # much lighter scene

    class Gen:
        async def remove_background(self, image_path):
            buf = io.BytesIO()
            _cutout_rgba((480, 320), source=src).save(buf, format="PNG")

            class R:
                b64_data = base64.b64encode(buf.getvalue()).decode("ascii")
                url = None
                local_path = None
            return R()

        async def close(self):
            return None

    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Gen())
    res = bgswap.bg_swap(src, bg_image=back, match_light=True, allow_cloud=True, out_dir=tmp_path)
    assert res.subject_identical is False
    assert res.light_shift != 0.0
    assert any("no longer byte-identical" in n for n in res.notes)


# ── product-set ───────────────────────────────────────────────────────
def test_product_set_protects_the_product_pixels(tmp_path, monkeypatch):
    from navig_generate.media.lab import productset

    src = _photo(tmp_path / "shot.png")

    class Gen:
        async def remove_background(self, image_path):
            buf = io.BytesIO()
            _cutout_rgba((480, 320), source=src).save(buf, format="PNG")

            class R:
                b64_data = base64.b64encode(buf.getvalue()).decode("ascii")
                url = None
                local_path = None
            return R()

        async def edit(self, image_path, prompt, mask_path=None):
            assert "ONLY the background" in prompt
            return _fake_generated(color=(30, 90, 200), noise=0.3, seed=5)

        async def close(self):
            return None

    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Gen())
    res = productset.product_set(src, ["marble counter, morning light", "dark studio"],
                                 out_dir=tmp_path, allow_cloud=True)
    assert len(res.shots) == 2 and res.ok
    assert all(s.product_identical for s in res.shots)
    assert Path(res.cutout).exists()


def test_product_set_needs_prompts():
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.productset import product_set

    with pytest.raises(LabError, match="at least one backdrop"):
        product_set("any.png", ["   "], allow_cloud=True)


# ── character ─────────────────────────────────────────────────────────
def test_character_scores_and_re_rolls_below_the_bar(tmp_path, monkeypatch):
    from navig_generate.media.lab import character as char_mod

    ref = _photo(tmp_path / "sheet.png")
    scores = iter([0.30, 0.72])
    calls = {"n": 0}
    seen = {"refs": False}

    def fake_embed(pil_images):
        if not seen["refs"]:       # character embeds the reference sheet once, before any candidate
            seen["refs"] = True
            return np.tile(np.array([[1.0, 0.0]], dtype="float32"), (len(pil_images), 1))
        s = next(scores)
        calls["n"] += 1
        v = np.zeros((len(pil_images), 2), dtype="float32")
        v[0] = (s, (1 - s ** 2) ** 0.5)      # cosine to the [1, 0] reference == s itself
        if len(pil_images) > 1:
            v[1:] = v[0]
        return v

    def fake_generate(**kw):
        assert kw["reference_images"] == [ref]      # references are actually passed through
        return [_fake_generated()]

    monkeypatch.setattr(char_mod, "_embed", fake_embed)
    monkeypatch.setattr("navig_generate.media.lab.common.generate_image", fake_generate)
    res = char_mod.character("Kai in a diner", [ref], min_similarity=0.5, tries=3, out_dir=tmp_path,
                             allow_cloud=True)
    assert len(res.attempts) == 2 and res.attempts[0].accepted is False
    assert res.attempts[1].accepted is True and res.best_similarity == 0.72
    assert calls["n"] == 2
    assert "below" in res.notes[0]
    # the rejected attempt is not left behind — and the report no longer points at its file
    assert res.attempts[0].output is None
    assert not list(tmp_path.glob("sheet.character.png"))
    assert Path(res.attempts[1].output).exists() and res.output == res.attempts[1].output


def test_character_without_a_bar_keeps_the_first_result(tmp_path, monkeypatch):
    from navig_generate.media.lab import character as char_mod

    ref = _photo(tmp_path / "sheet.png")
    monkeypatch.setattr(char_mod, "_embed", lambda imgs: np.tile(np.array([[1.0, 0.0]], dtype="float32"),
                                                                 (len(imgs), 1)))
    monkeypatch.setattr("navig_generate.media.lab.common.generate_image",
                        lambda **kw: [_fake_generated()])
    res = char_mod.character("Kai outside", [ref], out_dir=tmp_path, allow_cloud=True)
    assert len(res.attempts) == 1 and res.threshold is None


# ── cover ─────────────────────────────────────────────────────────────
@needs_ffmpeg
def test_cover_brief_is_derived_from_the_music(tmp_path):
    from navig_generate.media.lab.cover import build_brief

    track = _track(tmp_path / "t.wav", bars=4, bpm=100.0)
    b = build_brief(track, extra="minimal object")
    assert b["bpm"] == pytest.approx(100.0, abs=2)
    # A picture described in words: no numbers, no "cover", nothing that invites printed text.
    assert "full-bleed" in b["prompt"] and "painted in" in b["prompt"]
    assert not any(w in b["prompt"].lower() for w in ("bpm", "cover", "letter", "chart", "swatch"))
    assert not any(ch.isdigit() for ch in b["prompt"])
    assert b["palette"][0].startswith("#") and len(b["palette"]) == 5
    assert b["moods"] and b["key"]


@needs_ffmpeg
def test_cover_dry_run_spends_nothing(tmp_path, monkeypatch):
    import navig_generate.tools.image_generation as ig

    def boom(*a, **kw):
        raise AssertionError("dry-run must not call the provider")

    monkeypatch.setattr(ig, "ImageGenerator", boom)  # any construction would explode
    from navig_generate.media.lab.cover import cover

    res = cover(_track(tmp_path / "t.wav"), dry_run=True)
    assert res.dry_run and res.outputs == [] and res.brief["prompt"]


# ── CLI ───────────────────────────────────────────────────────────────
def test_cli_all_ten_verbs_exist_and_local_json_is_parseable(tmp_path):
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app

    r = CliRunner()
    help_out = r.invoke(generate_app, ["--help"]).output
    for verb in ("restore", "look-check", "sizes", "fix-text", "stamp", "remove",
                 "bg-swap", "product-set", "character", "cover"):
        assert verb in help_out, f"{verb} missing from navig generate --help"
    photo = str(_photo(tmp_path / "p.png"))
    res = r.invoke(generate_app, ["sizes", photo, "--to", "og", "--json"])
    assert res.exit_code == 0 and json.loads(res.output)["outputs"][0]["name"] == "og"


def test_cli_consent_gates_exit_2_with_the_consent_wording(tmp_path):
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app

    r = CliRunner()
    src = _photo(tmp_path / "p.png")
    mask = _mask_for(src)
    gates = [
        ["remove", str(src), "--mask", str(mask), "--prompt", "sky"],
        ["bg-swap", str(src), "--bg-prompt", "rainy alley"],
        ["product-set", str(src), "--bg", "marble counter"],
        ["character", "Kai in a diner", "--ref", str(src)],
    ]
    for args in gates:
        res = r.invoke(generate_app, args)
        text = (res.output or "").lower()
        assert res.exit_code == 2, (args[0], res.exit_code, text[:200])
        assert "allow cloud" in text, (args[0], text[:300])


# ── regressions found by the post-landing review ──────────────────────
def test_digest_outside_lines_up_pixels_and_mask_wherever_the_object_is():
    """It zipped 4 RGBA bytes against 1 mask byte: an object near the top read as 'changed'."""
    from navig_generate.media.lab.common import digest_outside

    src = Image.new("RGB", (200, 200), (90, 90, 90))
    for box in [(50, 5, 150, 40), (50, 150, 150, 195), (0, 0, 60, 60)]:
        mask = Image.new("L", src.size, 0)
        ImageDraw.Draw(mask).rectangle(box, fill=255)
        inside_only = src.copy()
        ImageDraw.Draw(inside_only).rectangle(box, fill=(250, 0, 0))
        assert digest_outside(src, mask) == digest_outside(inside_only, mask), box
        outside_too = inside_only.copy()
        outside_too.putpixel((199, 199) if box[3] < 190 else (199, 0), (1, 2, 3))
        assert digest_outside(src, mask) != digest_outside(outside_too, mask), box


def _rotated_jpeg(path: Path) -> Path:
    """A phone photo: 300x200 pixels stored with EXIF orientation 6 (shown 200x300)."""
    im = Image.new("RGB", (300, 200), (120, 140, 160))
    ImageDraw.Draw(im).rectangle((10, 10, 80, 60), fill=(240, 30, 30))
    exif = im.getexif()
    exif[0x0112] = 6
    im.save(path, exif=exif, quality=95)
    return path


def test_remove_uploads_the_upright_picture_and_proves_on_the_saved_file(tmp_path, monkeypatch):
    """The provider got the raw (rotated) file while the mask was built on the upright one."""
    from navig_generate.media.lab import remove as remove_mod

    src = _rotated_jpeg(tmp_path / "phone.jpg")
    upright_size = (200, 300)
    mask = Image.new("L", upright_size, 0)
    ImageDraw.Draw(mask).rectangle((40, 5, 160, 50), fill=255)      # near the TOP of the upright frame
    mask.save(tmp_path / "m.png")
    seen = {}

    class Gen:
        async def edit(self, image_path, prompt, mask_path=None):
            seen["image"] = Image.open(image_path).size
            seen["mask"] = Image.open(mask_path).size
            return _fake_generated(size=upright_size, color=(10, 120, 90), noise=0.4, seed=4)

        async def close(self):
            return None

    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Gen())
    res = remove_mod.remove_object(src, tmp_path / "m.png", "sky", out_dir=tmp_path, allow_cloud=True,
                                   ingest=False)
    # Upright (portrait, not the file's landscape pixels), on the provider's 2:3 canvas.
    assert seen["image"] == seen["mask"] == (1024, 1536)
    assert res.outside_unchanged is True
    assert Image.open(res.output).size == upright_size


def test_saliency_focus_is_not_shifted_down_right():
    from navig_generate.media.lab.sizes import saliency_focus

    for w, h, cx, cy in [(640, 360, 0.5, 0.5), (640, 360, 0.25, 0.3), (400, 600, 0.7, 0.75)]:
        im = Image.new("RGB", (w, h), (30, 30, 30))
        r = max(8, w // 30)
        ImageDraw.Draw(im).ellipse((cx * w - r, cy * h - r, cx * w + r, cy * h + r), fill=(255, 255, 255))
        fx, fy = saliency_focus(im)
        assert abs(fx - cx) < 0.03 and abs(fy - cy) < 0.03, ((w, h, cx, cy), (fx, fy))


def test_palette_and_grey_images_load_as_rgb_and_go_through_every_local_step(tmp_path):
    """An 8-bit PNG/GIF crashed fix-text: Pillow cannot blur a 'P' image."""
    from PIL import ImageFilter

    from navig_generate.media.lab.common import load
    from navig_generate.media.lab.look import look_check
    from navig_generate.media.lab.sizes import sizes

    src = _photo(tmp_path / "p.png")
    pal = tmp_path / "pal.png"
    Image.open(src).convert("P", palette=Image.Palette.ADAPTIVE).save(pal)
    grey = tmp_path / "grey.png"
    Image.open(src).convert("L").save(grey)
    for f in (pal, grey):
        img = load(f)[0]
        assert img.mode == "RGB", (f.name, img.mode)
        img.filter(ImageFilter.GaussianBlur(3))   # what fix-text does first
    assert sizes(pal, targets=["og"], out_dir=tmp_path, sheet=False).outputs
    assert look_check([pal], palette=["#E8B07A"], tolerance=99).entries


def test_transparency_survives_load_and_look_apply(tmp_path):
    from navig_generate.media.lab.common import load
    from navig_generate.media.lab.look import look_check

    rgba = Image.new("RGBA", (80, 60), (200, 50, 50, 255))
    ImageDraw.Draw(rgba).rectangle((0, 0, 30, 60), fill=(0, 0, 0, 0))
    rgba.save(tmp_path / "t.png")
    assert load(tmp_path / "t.png")[0].mode == "RGBA"
    res = look_check([tmp_path / "t.png"], palette=["#2050C0"], tolerance=99, apply=True, out_dir=tmp_path)
    out = Image.open(res.entries[0].output)
    assert out.mode == "RGBA" and out.getpixel((5, 5))[3] == 0 and out.getpixel((60, 30))[3] == 255


def test_bad_inputs_are_lab_errors_not_tracebacks(tmp_path):
    from navig_generate.media.lab.common import LabError, load
    from navig_generate.media.lab.look import look_check

    (tmp_path / "notes.png").write_text("not a picture")
    with pytest.raises(LabError, match="not an image"):
        load(tmp_path / "notes.png")
    with pytest.raises(LabError, match="not a colour"):
        look_check([_photo(tmp_path / "p.png")], palette=["#12zz45"])


def test_has_cutout_accepts_a_matte_that_never_hits_the_exact_extremes():
    from navig_generate.media.lab.common import has_cutout

    def matte(lo, hi):
        im = Image.new("RGBA", (20, 20), (9, 9, 9, lo))
        ImageDraw.Draw(im).rectangle((5, 5, 14, 14), fill=(9, 9, 9, hi))
        return im

    assert has_cutout(matte(0, 255))
    assert has_cutout(matte(3, 250))          # real mattes rarely reach 0 and 255 exactly
    assert not has_cutout(matte(255, 255))    # fully opaque: nothing separated
    assert not has_cutout(matte(0, 0))        # fully clear: no subject
    assert not has_cutout(Image.new("RGB", (4, 4)))


def test_character_count_scores_every_candidate_and_keeps_the_best(tmp_path, monkeypatch):
    """--count was accepted and ignored: it always generated one image."""
    from navig_generate.media.lab import character as char_mod

    ref = _photo(tmp_path / "sheet.png")
    asked = {}

    def fake_generate(**kw):
        asked["n"] = kw["n"]
        return [_fake_generated(color=c) for c in ((10, 10, 10), (200, 20, 20), (20, 200, 20))][: kw["n"]]

    def fake_embed(imgs):
        if len(imgs) == 1:                                    # the reference sheet
            return np.array([[1.0, 0.0]], dtype="float32")
        sims = [0.2, 0.9, 0.5][: len(imgs)]
        return np.array([[s, (1 - s * s) ** 0.5] for s in sims], dtype="float32")

    monkeypatch.setattr(char_mod, "_embed", fake_embed)
    monkeypatch.setattr("navig_generate.media.lab.common.generate_image", fake_generate)
    res = char_mod.character("Kai", [ref], n=3, out_dir=tmp_path, allow_cloud=True, ingest=False)
    assert asked["n"] == 3
    assert res.attempts[0].candidates == 3 and res.best_similarity == 0.9
    assert Image.open(res.output).convert("RGB").getpixel((5, 5)) == (200, 20, 20)
    with pytest.raises(char_mod.LabError, match="--count"):
        char_mod.character("Kai", [ref], n=9, allow_cloud=True)


@needs_ffmpeg
def test_cover_needs_consent_and_sends_its_palette(tmp_path, monkeypatch):
    """cover() spent money without --allow-cloud, and its derived palette never reached the prompt."""
    import navig_generate.tools.image_generation as ig
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.cover import cover

    def boom(*a, **kw):
        raise AssertionError("no provider may be built without consent")

    monkeypatch.setattr(ig, "ImageGenerator", boom)
    track = _track(tmp_path / "t.wav")
    with pytest.raises(LabError, match="allow cloud"):
        cover(track)
    brief = cover(track, dry_run=True).brief
    from navig_generate.media.lab.cover import colour_word

    # As colour words: a real model drew hex codes as a labelled swatch chart.
    assert all(colour_word(c) in brief["prompt"] for c in brief["palette"])
    assert "#" not in brief["prompt"]


def test_cover_colour_words_name_the_colours():
    from navig_generate.media.lab.cover import colour_word

    assert colour_word("#2222C0") == "blue"
    assert colour_word("#101014") == "near-black"
    assert colour_word("#1E8084") == "teal"
    assert colour_word("#F5D0E0") == "pale pink"
    assert colour_word("#808080") == "grey"
    assert colour_word("#3C235E") == "deep indigo"


def test_cli_stamp_describe_writes_each_files_own_alt(tmp_path, monkeypatch):
    """--describe described the first file and wrote that text into every file of the batch."""
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app
    from navig_generate.media.lab import stamp as stamp_mod

    files = [_photo(tmp_path / f"{name}.png") for name in ("cat", "dog")]
    written = {}
    monkeypatch.setattr(stamp_mod, "describe", lambda p: f"a picture called {Path(p).stem}")

    def fake_stamp(paths, *, alt=None, provider=None, prompt=None, note=None):
        for p in paths:
            written[Path(p).stem] = alt
        return stamp_mod.StampResult([stamp_mod.StampEntry(str(p), ["Description"], {}, []) for p in paths])

    monkeypatch.setattr(stamp_mod, "stamp", fake_stamp)
    res = CliRunner().invoke(generate_app, ["stamp", *map(str, files), "--describe", "--json"])
    assert res.exit_code == 0, res.output
    assert written == {"cat": "a picture called cat", "dog": "a picture called dog"}


def test_cli_remove_exits_1_when_its_own_proof_fails(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app
    from navig_generate.media.lab import remove as remove_mod

    src = _photo(tmp_path / "p.png")
    mask = _mask_for(src)
    monkeypatch.setattr(remove_mod, "remove_object",
                        lambda *a, **k: remove_mod.RemoveResult(str(src), str(src), "sky", False, 5.0))
    for extra in ([], ["--json"]):
        res = CliRunner().invoke(generate_app, ["remove", str(src), "--mask", str(mask), "--prompt", "sky",
                                                "--allow-cloud", *extra])
        assert res.exit_code == 1, (extra, res.output)


# ── second review: edge fringe and key spellings ──────────────────────
def _greenscreen_disc(size=120, r=36):
    """A red disc shot on green, with a true anti-aliased edge (drawn 4× and reduced)."""
    big = size * 4
    cov = Image.new("L", (big, big), 0)
    ImageDraw.Draw(cov).ellipse((big // 2 - r * 4, big // 2 - r * 4, big // 2 + r * 4, big // 2 + r * 4), fill=255)
    alpha = np.asarray(cov.resize((size, size), Image.Resampling.BOX), dtype="uint8")
    a = alpha.astype("float32")[..., None] / 255.0
    src = a * np.array([220, 30, 30], "float32") + (1 - a) * np.array([0, 200, 0], "float32")
    return np.rint(src).astype("uint8"), alpha


def test_edge_composite_leaves_no_fringe_of_the_old_background():
    """The rim was pasted from the source as-is: a band of the old green around the subject."""
    from navig_generate.media.lab.common import edge_composite

    src, alpha = _greenscreen_disc()
    blue = np.zeros_like(src)
    blue[...] = (0, 0, 220)
    keep = alpha >= 240
    out = edge_composite(src, alpha, blue, feather=3, keep=keep)
    assert np.array_equal(out[keep], src[keep])                    # the core is the source's bytes
    edge = (alpha > 0) & ~keep
    assert edge.sum() > 50
    assert int(out[..., 1][edge].max()) <= 45, int(out[..., 1][edge].max())   # red→blue blend only
    assert int(out[..., 1].max()) <= 45                            # nowhere else either


def test_edge_composite_is_fast_enough_for_a_camera_photo(monkeypatch):
    """The un-mix works only near the rim. Measured as the pixels it processes, not seconds:
    a wall-clock bar failed on a loaded machine (8.7–14.7 s) whatever the code did."""
    import time

    from navig_generate.media.lab import common

    h, w = 3000, 4000
    alpha = np.zeros((h, w), "uint8")
    alpha[800:2200, 1200:2800] = 255
    src = np.full((h, w, 3), 90, "uint8")
    worked = []
    real_blend = common._edge_blend

    def counting_blend(s, a, b, r):
        worked.append(a.size)
        return real_blend(s, a, b, r)

    monkeypatch.setattr(common, "_edge_blend", counting_blend)
    t = time.perf_counter()
    common.edge_composite(src, alpha, src, feather=2, keep=alpha >= 240)
    # whole frame 12 M px · subject bounding box 2.4 M · rim tiles ≈ 1.3 M
    assert sum(worked) < 1_600_000, sum(worked)
    assert time.perf_counter() - t < 60   # only a gross slowdown; the work bound above is the real check


def test_edge_composite_rim_matches_an_exact_float64_blend_on_a_large_frame():
    """The rim was off by up to 18 levels on a 2 MP frame: float32 running sums over the
    subject's whole bounding box lost precision. Tiles keep the sums short."""
    from PIL import ImageFilter

    from navig_generate.media.lab import common

    rng = np.random.default_rng(2)
    h, w = 1200, 1600
    src = rng.integers(0, 256, (h, w, 3), dtype="uint8")
    back = rng.integers(0, 256, (h, w, 3), dtype="uint8")
    yy, xx = np.mgrid[:h, :w]
    disc = ((yy - h / 2) ** 2 / (h * .4) ** 2 + (xx - w / 2) ** 2 / (w * .4) ** 2) < 1
    alpha = np.asarray(Image.fromarray((disc * 255).astype("uint8")).filter(ImageFilter.GaussianBlur(3)))
    keep = alpha >= 240
    got = common.edge_composite(src, alpha, back, feather=2, keep=keep).astype(int)

    def box64(a, r):
        k = 2 * r + 1
        c = np.cumsum(np.pad(a.astype("float64"), [(r + 1, r)] + [(0, 0)] * (a.ndim - 1)), axis=0)
        a = c[k:] - c[:-k]
        c = np.cumsum(np.pad(a, [(0, 0), (r + 1, r)] + [(0, 0)] * (a.ndim - 2)), axis=1)
        return c[:, k:] - c[:, :-k]

    real_box = common._box
    common._box = box64
    try:
        exact = common.edge_composite(src, alpha, back, feather=2, keep=keep).astype(int)
    finally:
        common._box = real_box
    assert int(np.abs(got - exact).max()) <= 1


def test_cover_palette_reads_flats_and_sharps_alike():
    """'Db' fell through to C's hue: every flat-named key got a red cover."""
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.cover import palette_for

    bands = {"low": 0.3, "mid": 0.4, "high": 0.3}
    for flat, sharp in [("Db", "C#"), ("Bb", "A#"), ("e♭", "D#"), ("Cb", "B"), ("E#", "F"), ("g", "G")]:
        assert palette_for(flat, "major", bands) == palette_for(sharp, "major", bands), flat
    assert palette_for("Db", "major", bands) != palette_for("C", "major", bands)
    with pytest.raises(LabError, match="key root"):
        palette_for("H", "major", bands)


# ── round 3: non-Latin text, edge cases, transparency, paid attempts ──
def test_fix_text_reads_back_non_latin_text(tmp_path):
    from navig.core import ocr as core_ocr

    from navig_generate.media.lab import fixtext

    assert fixtext._normalise("ОТКРЫТО 24Ч") == "открыто24ч"   # was "" — never "seen"
    assert fixtext._normalise("Café") == "café"
    if core_ocr.ocr_unavailable_reason() or "rus" not in core_ocr.installed_ocr_languages():
        pytest.skip("needs Tesseract with the rus language pack")
    if fixtext.pick_font("ОТКРЫТО") is None:
        pytest.skip("no installed face covers Cyrillic")
    src = _sign(tmp_path / "ru.png", "OTKPbITO")
    res = fixtext.fix_text(src, "ОТКРЫТО", out_dir=tmp_path)
    assert res.expected_seen is True, (res.after, res.notes)


def test_fix_text_picks_the_tone_from_the_box_at_the_frame_edge():
    from navig_generate.media.lab.fixtext import _draw_fitted

    img = Image.new("RGB", (240, 60), (20, 20, 20))
    img.putpixel((0, 0), (255, 255, 255))           # the corner the old code sampled alone
    out = _draw_fitted(img, (10, 0, 230, 40), "OPEN")
    box = np.asarray(out.crop((10, 0, 230, 40)).convert("L"))
    assert box.max() > 200                            # light text on the dark sign, not dark-on-dark


def test_sizes_pad_fills_the_frame_and_keeps_transparency(tmp_path, monkeypatch):
    from navig_generate.media.lab import sizes as sizes_mod

    monkeypatch.setattr(sizes_mod, "face_boxes", lambda img: [])
    src = tmp_path / "logo.png"
    Image.new("RGB", (200, 100), (200, 30, 30)).save(src)
    res = sizes_mod.sizes(src, targets=["story"], pad=True, out_dir=tmp_path, sheet=False)
    a = np.asarray(Image.open(res.outputs[0].output).convert("RGB"))
    red_cols = ((a[..., 0] > 150) & (a[..., 1] < 80)).any(axis=0)
    assert red_cols.all()                             # scaled up to the full width, not a 1 % stamp
    assert any("enlarged" in n for n in res.notes)
    cut = tmp_path / "cut.png"
    rgba = Image.new("RGBA", (300, 300), (0, 0, 0, 0))
    ImageDraw.Draw(rgba).ellipse((50, 50, 250, 250), fill=(0, 200, 0, 255))
    rgba.save(cut)
    out = Image.open(sizes_mod.sizes(cut, targets=["og"], pad=True, out_dir=tmp_path, sheet=False).outputs[0].output)
    assert out.mode == "RGBA" and out.getpixel((5, 5))[3] == 0   # bars stay clear, not black


def test_look_apply_reports_the_new_score(tmp_path):
    from navig_generate.media.lab.look import look_check

    res = look_check([_photo(tmp_path / "warm.png")], palette=["#E8B07A", "#C25A2A", "#4A3524"],
                     tolerance=60, apply=True, out_dir=tmp_path)
    e = res.entries[0]
    assert e.de_after is not None and e.de_after < e.de
    assert "de_after" in res.to_dict()["entries"][0]


def test_remove_keeps_the_sources_transparency(tmp_path, monkeypatch):
    from navig_generate.media.lab import remove as remove_mod

    src = tmp_path / "cut.png"
    _cutout_rgba((480, 320), _photo(tmp_path / "p.png")).save(src)
    mask = _mask_for(tmp_path / "p.png")

    class Gen:
        async def edit(self, image_path, prompt, mask_path=None):
            return _fake_generated(color=(10, 120, 90))

        async def close(self):
            return None

    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Gen())
    res = remove_mod.remove_object(src, mask, "nothing", out_dir=tmp_path, allow_cloud=True)
    out = Image.open(res.output)
    assert out.mode == "RGBA"
    assert np.array_equal(np.asarray(out.getchannel("A")), np.asarray(Image.open(src).getchannel("A")))
    assert res.outside_unchanged is True


def test_restore_keeps_transparency(tmp_path):
    from navig_generate.media.lab.restore import restore

    src = tmp_path / "logo.png"
    img = Image.new("RGBA", (120, 80), (0, 0, 0, 0))
    ImageDraw.Draw(img).ellipse((20, 10, 100, 70), fill=(220, 40, 40, 255))
    img.save(src)
    res = restore(src, out_dir=tmp_path, heatmap=False)
    out = Image.open(res.output)
    assert out.mode == "RGBA" and out.size == (480, 320)
    assert out.getpixel((4, 4))[3] == 0 and out.getpixel((240, 160))[3] == 255


def test_character_failed_re_roll_keeps_the_paid_attempt(tmp_path, monkeypatch):
    from navig_generate.media.lab import character as char_mod
    from navig_generate.media.lab.common import LabError

    ref = _photo(tmp_path / "sheet.png")
    first = {"refs": True}

    def fake_embed(imgs):
        if first["refs"]:
            first["refs"] = False
            return np.tile(np.array([[1.0, 0.0]], dtype="float32"), (len(imgs), 1))
        return np.tile(np.array([[0.3, 0.954]], dtype="float32"), (len(imgs), 1))

    calls = iter([[_fake_generated()], LabError("image generation failed: quota")])

    def fake_generate(**kw):
        nxt = next(calls)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    monkeypatch.setattr(char_mod, "_embed", fake_embed)
    monkeypatch.setattr("navig_generate.media.lab.common.generate_image", fake_generate)
    res = char_mod.character("Kai", [ref], min_similarity=0.5, tries=3, out_dir=tmp_path, allow_cloud=True)
    assert res.output and Path(res.output).exists() and len(res.attempts) == 1
    assert any("attempt 2 failed" in n and "quota" in n for n in res.notes)
    # a single below-bar try says it never reached the bar — not that it is "re-rolling"
    first["refs"] = True
    calls = iter([[_fake_generated()]])
    one = char_mod.character("Kai", [ref], min_similarity=0.5, tries=1, out_dir=tmp_path, allow_cloud=True)
    assert not any("re-rolling" in n for n in one.notes) and any("never reached" in n for n in one.notes)


# ── round 4: CLI verdicts and option conflicts ────────────────────────
def test_bg_swap_refuses_when_no_subject_was_separated(tmp_path, monkeypatch):
    # A flat frame is all "backdrop" to the local cutter: the swap used to write the new
    # background alone, ingest it, and exit 0 with a vague note.
    from navig_generate.media.lab import bgswap
    from navig_generate.media.lab.common import LabError

    flat = tmp_path / "flat.png"
    Image.new("RGB", (80, 60), (50, 50, 50)).save(flat)
    back = _photo(tmp_path / "b.png")
    ingested = []
    monkeypatch.setattr(bgswap, "ingest_output", lambda *a, **k: ingested.append(a) or True)
    with pytest.raises(LabError, match="no subject could be separated"):
        bgswap.bg_swap(flat, bg_image=back, out_dir=tmp_path / "o")
    assert not ingested
    assert not list((tmp_path / "o").glob("*.swapped*.png"))


def test_bg_swap_refuses_a_file_and_a_prompt_together(tmp_path):
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app
    from navig_generate.media.lab.bgswap import bg_swap
    from navig_generate.media.lab.common import LabError

    src = _photo(tmp_path / "p.png")
    back = _photo(tmp_path / "b.png")
    with pytest.raises(LabError, match="not both"):
        bg_swap(src, bg_image=back, bg_prompt="rainy alley", allow_cloud=True)
    res = CliRunner().invoke(generate_app, ["bg-swap", str(src), "--bg", str(back), "--bg-prompt", "x"])
    assert res.exit_code == 2 and "not both" in res.output


def test_cli_product_set_exits_1_when_a_product_proof_fails(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app
    from navig_generate.media.lab import productset

    bad = productset.ProductSetResult("s.png", [productset.ProductShot("marble", "o.png", False, False)], "c.png")
    monkeypatch.setattr(productset, "product_set", lambda *a, **k: bad)
    src = _photo(tmp_path / "p.png")
    res = CliRunner().invoke(generate_app, ["product-set", str(src), "--bg", "marble", "--allow-cloud"])
    assert res.exit_code == 1, res.output       # the table view agrees with --json, not exit 0


def test_cli_sizes_prints_a_table_with_the_focus(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app
    from navig_generate.media.lab import sizes as sizes_mod

    monkeypatch.setattr(sizes_mod, "face_boxes", lambda img: [])
    res = CliRunner().invoke(generate_app, ["sizes", str(_photo(tmp_path / "p.png")), "--to", "og", "--no-sheet"],
                             env={"COLUMNS": "160"})
    assert res.exit_code == 0 and "centred on" in res.output and "salience" in res.output


def test_cli_look_check_on_a_folder_skips_its_own_earlier_copies(tmp_path):
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app

    folder = tmp_path / "imgs"
    folder.mkdir()
    _photo(folder / "a.png")
    args = ["look-check", str(folder), "--palette", "#E8B07A,#C25A2A", "--tolerance", "200", "--apply", "--json"]
    first = CliRunner().invoke(generate_app, args)
    assert first.exit_code == 0, first.output
    second = CliRunner().invoke(generate_app, args)
    assert second.exit_code == 0, second.output
    names = sorted(p.name for p in folder.iterdir())
    # one source, its two runs' copies — never a copy of a copy
    assert names == ["a.look-2.png", "a.look.png", "a.png"], names
    # a copy named on the command line is still checked
    third = CliRunner().invoke(generate_app, ["look-check", str(folder / "a.look.png"), "--palette", "#E8B07A",
                                              "--tolerance", "200", "--json"])
    assert third.exit_code == 0 and "a.look.png" in third.output


def test_product_set_keeps_made_shots_when_a_later_backdrop_fails(tmp_path, monkeypatch):
    from navig_generate.media.lab import productset

    src = _photo(tmp_path / "shot.png")
    calls = {"n": 0}

    class Gen:
        async def remove_background(self, image_path):
            buf = io.BytesIO()
            _cutout_rgba((480, 320), source=src).save(buf, format="PNG")

            class R:
                b64_data = base64.b64encode(buf.getvalue()).decode("ascii")
                url = None
                local_path = None
            return R()

        async def edit(self, image_path, prompt, mask_path=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("quota exhausted")
            return _fake_generated(color=(30, 90, 200))

        async def close(self):
            return None

    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Gen())
    res = productset.product_set(src, ["marble", "studio", "beach"], out_dir=tmp_path, allow_cloud=True)
    assert len(res.shots) == 1 and Path(res.shots[0].output).exists()
    assert res.failed == ["studio", "beach"] and not res.ok
    assert any("quota exhausted" in n for n in res.notes)
    calls["n"] = 1                                   # the very first backdrop fails: nothing to keep
    with pytest.raises(productset.LabError, match="backdrop edit failed"):
        productset.product_set(src, ["studio"], out_dir=tmp_path, allow_cloud=True)


def test_cover_refuses_before_analysing_and_keeps_good_images(tmp_path, monkeypatch):
    from navig_generate.media.lab import cover as cover_mod
    from navig_generate.media.lab.common import LabError

    analysed = {"n": 0}
    brief = {"prompt": "p", "key": "C major", "bpm": 100, "moods": ["calm"], "palette": ["#000000"]}

    def fake_brief(*a, **k):
        analysed["n"] += 1
        return dict(brief)

    monkeypatch.setattr(cover_mod, "build_brief", fake_brief)
    track = tmp_path / "t.wav"
    track.write_bytes(b"x")
    with pytest.raises(LabError, match="allow cloud"):
        cover_mod.cover(track)
    with pytest.raises(LabError, match="unknown provider"):
        cover_mod.cover(track, allow_cloud=True, provider="nope")
    assert analysed["n"] == 0                          # neither refusal paid for an analysis

    class Broken:
        b64_data = None
        url = None
        local_path = None

    class Gen:
        def __init__(self, *a, **k):
            self.config = type("C", (), {"provider": None})()

        async def generate(self, prompt, n=1):
            return [_fake_generated(), Broken()]

        async def close(self):
            return None

    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", Gen)
    res = cover_mod.cover(track, n=2, out_dir=tmp_path, allow_cloud=True, ingest=False)
    assert len(res.outputs) == 1 and Path(res.outputs[0]).exists()
    assert any("cover 2 of 2" in n for n in res.notes)


def test_describe_sends_an_upright_bounded_copy(tmp_path, monkeypatch):
    import navig_sdk.ai as sdk_ai

    from navig_generate.media.lab import stamp as stamp_mod

    big = tmp_path / "huge.tif"
    Image.new("RGB", (4000, 1000), (20, 120, 200)).save(big)
    seen = {}

    def fake_generate(messages, system=None, **kw):
        part = messages[0]["content"][1]
        seen["part"] = part
        return '  "A wide blue banner."  '

    monkeypatch.setattr(sdk_ai, "generate", fake_generate)
    monkeypatch.setattr(sdk_ai, "image_part", lambda data, media_type: {"data": data, "media": media_type})
    assert stamp_mod.describe(big) == "A wide blue banner."
    sent = Image.open(io.BytesIO(seen["part"]["data"]))
    assert seen["part"]["media"] == "image/jpeg" and max(sent.size) == stamp_mod.VISION_SIDE


def test_bg_swap_says_why_recraft_was_not_used(tmp_path, monkeypatch):
    from navig_generate.media.lab import bgswap

    src = tmp_path / "plain.png"
    img = Image.new("RGB", (240, 160), (250, 250, 250))
    ImageDraw.Draw(img).ellipse((80, 40, 160, 120), fill=(200, 40, 40))
    img.save(src)
    back = tmp_path / "back.png"
    Image.new("RGB", (240, 160), (20, 60, 160)).save(back)

    class Gen:
        async def remove_background(self, image_path):
            raise RuntimeError("RECRAFT_API_TOKEN is not set")

        async def close(self):
            return None

    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Gen())
    res = bgswap.bg_swap(src, bg_image=back, allow_cloud=True, out_dir=tmp_path, ingest=False)
    assert res.matte == "solid-local"
    assert any(n.startswith("Recraft could not") and "RECRAFT_API_TOKEN is not set" in n for n in res.notes)


def test_look_check_ignores_what_is_under_transparent_pixels(tmp_path):
    from navig_generate.media.lab.look import look_check

    # A red product on a clear field whose hidden RGB is black: the verdict and the move must
    # be about the red, not the invisible black.
    arr = np.zeros((100, 100, 4), dtype="uint8")
    arr[30:70, 30:70] = (220, 40, 40, 255)
    src = tmp_path / "cut.png"
    Image.fromarray(arr, "RGBA").save(src)
    res = look_check([src], palette=["#DC2828"], tolerance=3, apply=True, out_dir=tmp_path)
    entry = res.entries[0]
    assert entry.passed and entry.de < 1.0
    moved = Image.open(entry.output)
    assert moved.mode == "RGBA" and moved.getpixel((50, 50))[3] == 255 and moved.getpixel((5, 5))[3] == 0
    r, g, b, _ = moved.getpixel((50, 50))
    assert abs(r - 220) <= 3 and abs(g - 40) <= 3  # already on palette: barely moved
    with pytest.raises(Exception, match="fully transparent"):
        clear = tmp_path / "clear.png"
        Image.fromarray(np.zeros((10, 10, 4), dtype="uint8"), "RGBA").save(clear)
        look_check([clear], palette=["#DC2828"])


def test_restore_refuses_before_touching_the_model(tmp_path, monkeypatch):
    from navig_generate.media.lab import restore as restore_mod
    from navig_generate.media.lab.common import LabError
    from navig_generate.wallpaper import sr

    def no_download():
        raise AssertionError("the model was fetched before the image was checked")

    monkeypatch.setattr(restore_mod, "ensure_model", no_download)
    monkeypatch.setattr(sr, "available", lambda: True)
    with pytest.raises(LabError, match="larger than"):
        restore_mod.restore(_photo(tmp_path / "big.png", (500, 500)), max_side=200)
    with pytest.raises(LabError):
        restore_mod.restore(tmp_path / "missing.png")
    # under 8 px a side the tiled upscaler returns nothing — said as "too small", not "model missing"
    with pytest.raises(LabError, match="too small"):
        restore_mod.restore(_photo(tmp_path / "strip.png", (200, 4)))


def test_remove_refuses_an_empty_mask_before_paying(tmp_path, monkeypatch):
    from navig_generate.media.lab import remove as remove_mod
    from navig_generate.media.lab.common import LabError
    import navig_generate.tools.image_generation as ig

    src = _photo(tmp_path / "p.png")
    mask = tmp_path / "m.png"
    Image.new("L", (480, 320), 0).save(mask)
    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: pytest.fail("the provider was called"))
    with pytest.raises(LabError, match="no white area"):
        remove_mod.remove_object(src, mask, "empty pavement", allow_cloud=True)


def test_remove_reads_a_transparent_layer_mask_and_refuses_a_whole_frame_one(tmp_path, monkeypatch):
    from navig_generate.media.lab import remove as remove_mod
    from navig_generate.media.lab.common import LabError
    import navig_generate.tools.image_generation as ig

    src = _photo(tmp_path / "p.png")
    # White strokes on a transparent layer whose hidden pixels are white too (a common export).
    layer = Image.new("RGBA", (480, 320), (255, 255, 255, 0))
    layer.paste((255, 255, 255, 255), (100, 100, 160, 160))
    mask = tmp_path / "layer.png"
    layer.save(mask)
    m = remove_mod._read_mask(mask)
    assert m.getpixel((10, 10)) == 0 and m.getpixel((130, 130)) == 255
    # A mask that leaves nothing of the original is refused before the provider is paid.
    full = tmp_path / "full.png"
    Image.new("L", (480, 320), 255).save(full)
    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: pytest.fail("the provider was called"))
    with pytest.raises(LabError, match="whole picture"):
        remove_mod.remove_object(src, full, "empty pavement", allow_cloud=True)


def test_provider_failures_become_lab_errors(tmp_path, monkeypatch):
    from navig_generate.media.lab import bgswap, remove as remove_mod
    from navig_generate.media.lab.common import LabError
    import navig_generate.tools.image_generation as ig

    class Broken:
        async def edit(self, *a, **k):
            raise RuntimeError("quota exceeded")

        async def remove_background(self, *a, **k):
            raise RuntimeError("no key")

        async def close(self):
            return None

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Broken())
    src = _photo(tmp_path / "p.png")
    mask = tmp_path / "m.png"
    m = Image.new("L", (480, 320), 0)
    ImageDraw.Draw(m).rectangle((10, 10, 60, 60), fill=255)
    m.save(mask)
    with pytest.raises(LabError, match="quota exceeded"):
        remove_mod.remove_object(src, mask, "empty pavement", allow_cloud=True)
    plain = tmp_path / "plain.png"
    img = Image.new("RGB", (240, 160), (250, 250, 250))
    ImageDraw.Draw(img).ellipse((80, 40, 160, 120), fill=(200, 40, 40))
    img.save(plain)
    with pytest.raises(LabError, match="quota exceeded"):
        bgswap.bg_swap(plain, bg_prompt="rainy alley", allow_cloud=True)
    from navig_generate.media.lab import productset

    with pytest.raises(LabError, match="cut-out failed: no key"):
        productset.product_set(src, ["marble counter"], allow_cloud=True)


def test_bg_swap_keeps_the_paid_cutout_when_the_background_fails(tmp_path, monkeypatch):
    """A failed generated background threw away the Recraft cut-out that was already paid for."""
    import io

    from navig_generate.media.lab import bgswap
    from navig_generate.media.lab.common import LabError
    import navig_generate.tools.image_generation as ig

    plain = tmp_path / "plain.png"
    img = Image.new("RGB", (240, 160), (250, 250, 250))
    ImageDraw.Draw(img).ellipse((80, 40, 160, 120), fill=(200, 40, 40))
    img.save(plain)
    cut = Image.new("RGBA", (240, 160), (0, 0, 0, 0))
    ImageDraw.Draw(cut).ellipse((80, 40, 160, 120), fill=(200, 40, 40, 255))
    buf = io.BytesIO()
    cut.save(buf, "PNG")

    class HalfPaid:
        async def remove_background(self, *a, **k):
            return buf.getvalue()

        async def edit(self, *a, **k):
            raise RuntimeError("402 Payment Required")

        async def close(self):
            return None

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: HalfPaid())
    with pytest.raises(LabError, match="402 Payment Required.*cut-out was kept"):
        bgswap.bg_swap(plain, bg_prompt="rainy alley", out_dir=tmp_path / "out", allow_cloud=True)
    kept = list((tmp_path / "out").glob("*cutout*.png"))
    assert len(kept) == 1 and Image.open(kept[0]).mode == "RGBA"


def test_sizes_keeps_faces_whole_or_the_largest_one(tmp_path):
    from navig_generate.media.lab.sizes import _start, crop_to

    # Two faces at the edges of a 1600-wide frame; the mean is the empty middle.
    img = Image.new("RGB", (1600, 900), (90, 90, 90))
    keep = (100 / 1600, 300 / 900, 1500 / 1600, 500 / 900)
    # Square 900×900 crop on 1600 width: the span (1400 px) does not fit → the largest face.
    primary = (1400 / 1600, 400 / 900)          # the right-hand face is the bigger one
    _, how = crop_to(img, (900, 900), centre=(0.5, 0.45), pad=False, keep=keep, primary=primary)
    assert how == "cover-crop"
    x0 = _start(0.5, 1600, 900, (keep[0], keep[2]), primary[0])
    assert x0 <= 1300 <= 1500 <= x0 + 900       # the whole right face (1300–1500) is in frame
    # A span that fits moves the window just enough to hold both faces.
    x0 = _start(0.5, 1600, 900, (500 / 1600, 1300 / 1600), None)
    assert x0 <= 500 and x0 + 900 >= 1300
    # No faces: plain centring, clamped to the frame.
    assert _start(0.99, 1600, 900, None, None) == 700


def test_character_needs_a_scene_and_wraps_a_first_failure(tmp_path, monkeypatch):
    from navig_generate.media.lab import character as char_mod
    from navig_generate.media.lab.common import LabError

    ref = _photo(tmp_path / "sheet.png")
    monkeypatch.setattr(char_mod, "_embed", lambda imgs: np.ones((len(imgs), 2), dtype="float32"))

    def broken(**kw):
        raise RuntimeError("HTTP 429 quota")

    monkeypatch.setattr("navig_generate.media.lab.common.generate_image", broken)
    with pytest.raises(LabError, match="give the scene"):
        char_mod.character("   ", [ref], allow_cloud=True)
    with pytest.raises(LabError, match="image generation failed: HTTP 429 quota"):
        char_mod.character("Kai on a train", [ref], allow_cloud=True, out_dir=tmp_path)


def test_cli_lab_verb_without_pillow_names_the_extra(monkeypatch):
    import importlib.util

    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "PIL" else real(name, *a))
    res = CliRunner().invoke(generate_app, ["sizes", "missing.png"])
    assert res.exit_code == 2, res.output
    assert "navig-generate[lab]" in res.output and "Pillow" in res.output


# --------------------------------------------------------------------------- #
# round 12 — review findings
# --------------------------------------------------------------------------- #
def test_open_rgb_scales_a_16_bit_scan_instead_of_clipping_it(tmp_path):
    """Pillow's convert('RGB') clips I;16 at 255: a 16-bit greyscale ramp came out white."""
    from navig_generate.media.lab.common import open_rgb

    ramp = np.tile(np.linspace(0, 65535, 256).astype("uint16"), (16, 1))
    path = tmp_path / "scan16.png"
    Image.fromarray(ramp).save(path)
    assert Image.open(path).mode.startswith("I")
    got = np.asarray(open_rgb(path), dtype="float64")
    assert got.shape == (16, 256, 3)
    assert 120 < got.mean() < 135                       # a ramp, not 254.5 (all white)
    assert got[0, 0, 0] == 0 and got[0, -1, 0] == 255


def test_bg_swap_without_a_background_refuses_before_the_paid_cutout(tmp_path, monkeypatch):
    from navig_generate.media.lab import bgswap
    from navig_generate.media.lab.common import LabError

    called = []
    monkeypatch.setattr(bgswap, "_matte", lambda *a, **k: called.append(1))
    with pytest.raises(LabError, match="--bg-prompt"):
        bgswap.bg_swap(_photo(tmp_path / "p.png"), allow_cloud=True)
    assert called == []                                 # no Recraft call was paid for


def test_bg_swap_cover_fits_a_background_of_another_shape(tmp_path, monkeypatch):
    """A 3:1 backdrop used to be squashed onto a 3:2 photo; it is centre-cropped now."""
    from navig_generate.media.lab import bgswap

    src = _photo(tmp_path / "p.png")
    w, h = Image.open(src).size
    back = Image.new("RGB", (w * 3, h), (220, 20, 20))           # red sides …
    back.paste((20, 60, 200), (w, 0, 2 * w, h))                  # … a blue middle the size of the photo
    back_path = tmp_path / "wide.png"
    back.save(back_path)

    class Gen:
        async def remove_background(self, image_path):
            buf = io.BytesIO()
            _cutout_rgba((w, h), source=src).save(buf, format="PNG")

            class R:
                b64_data = base64.b64encode(buf.getvalue()).decode("ascii")
                url = None
                local_path = None
            return R()

        async def close(self):
            return None

    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Gen())
    res = bgswap.bg_swap(src, bg_image=back_path, allow_cloud=True, out_dir=tmp_path)
    out = np.asarray(Image.open(res.output).convert("RGB"), dtype="int32")
    corner = out[2, 2]
    assert corner[2] > 150 and corner[0] < 60, corner             # the blue middle, not a squashed red side


def test_remove_refuses_a_mask_of_another_shape_before_paying(tmp_path):
    from navig_generate.media.lab.common import LabError
    from navig_generate.media.lab.remove import remove_object

    src = _photo(tmp_path / "p.png")
    w, h = Image.open(src).size
    mask = tmp_path / "m.png"
    m = Image.new("L", (h, w), 0)                                 # the un-rotated shape
    m.paste(255, (10, 10, 40, 40))
    m.save(mask)
    with pytest.raises(LabError, match="same shape"):
        remove_object(src, mask, "sky", allow_cloud=True, out_dir=tmp_path)


def test_character_sends_an_exif_rotated_reference_upright(tmp_path, monkeypatch):
    from navig_generate.media.lab import character as char_mod

    ref = tmp_path / "phone.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6                                              # "rotate 90° CW to view"
    Image.new("RGB", (60, 40), (200, 120, 40)).save(ref, exif=exif)
    sent = {}

    def fake_generate(**kw):
        (path,) = kw["reference_images"]
        sent["path"] = Path(path)
        with Image.open(path) as im:
            sent["size"] = im.size
        return [_fake_generated()]

    monkeypatch.setattr(char_mod, "_embed", lambda imgs: np.tile(np.array([[1.0, 0.0]], "float32"), (len(imgs), 1)))
    monkeypatch.setattr("navig_generate.media.lab.common.generate_image", fake_generate)
    char_mod.character("Kai in a diner", [ref], out_dir=tmp_path, allow_cloud=True, ingest=False)
    assert sent["path"] != ref and sent["size"] == (40, 60)       # the upright copy, not the sideways file


def test_cli_character_exits_1_when_the_bar_is_never_met(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app
    from navig_generate.media.lab import character as char_mod

    ref = _photo(tmp_path / "sheet.png")
    kept = tmp_path / "sheet.character.png"
    Image.new("RGB", (8, 8)).save(kept)

    def fake_character(scene, refs, **kw):
        res = char_mod.CharacterResult(scene, [str(r) for r in refs], str(kept), 0.41, kw["min_similarity"])
        res.attempts = [char_mod.Attempt(1, 0.41, str(kept), False, 1)]
        return res

    monkeypatch.setattr(char_mod, "character", fake_character)
    args = ["character", "Kai", "--ref", str(ref), "--min-similarity", "0.8", "--allow-cloud"]
    res = CliRunner().invoke(generate_app, args)
    assert res.exit_code == 1 and "min-similarity" in res.output
    res = CliRunner().invoke(generate_app, [*args, "--json"])
    assert res.exit_code == 1 and '"met_threshold": false' in res.output


def test_cli_conflicting_options_are_refused_not_ignored(tmp_path):
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app

    img = _photo(tmp_path / "p.png")
    res = CliRunner().invoke(generate_app, ["look-check", str(img), "--palette", "#101010", "--preset", "x"])
    assert res.exit_code == 2 and "not both" in res.output
    res = CliRunner().invoke(generate_app, ["stamp", str(img), "--alt", "a cat", "--describe"])
    assert res.exit_code == 2 and "not both" in res.output


# ── round 13: provider answers are never stretched ────────────────────


def _png_result(img, path):
    """A GeneratedImage-shaped result carrying exactly ``img`` (lossless)."""
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    class Fake:
        provider = type("P", (), {"value": "fake"})()
        model = "fake-model"
        b64_data = base64.b64encode(buf.getvalue()).decode("ascii")
        url = None
        local_path = None
    return Fake()


def _grid_photo(size):
    """A picture whose every cell is distinct, so any stretch or shift shows up in the pixels."""
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w]
    rgb = np.stack([(xx * 255 // max(1, w - 1)), (yy * 255 // max(1, h - 1)), ((xx // 16 + yy // 16) % 2) * 200],
                   axis=-1).astype("uint8")
    return Image.fromarray(rgb, "RGB")


def test_canvas_round_trip_keeps_the_picture_in_place_for_every_shape():
    from navig_generate.media.lab.common import EDIT_CANVASES, Canvas

    for size in [(400, 300), (300, 400), (500, 500), (1920, 1080), (1000, 1600)]:
        c = Canvas(size)
        assert c.size in EDIT_CANVASES
        pic = _grid_photo(size)
        # A provider that answers the canvas unchanged must give the source back in place.
        back = np.asarray(c.take(c.place(pic)), dtype="int16")
        assert back.shape[:2] == size[::-1]
        assert np.abs(back - np.asarray(pic, dtype="int16")).mean() < 6, size
        x0, y0, x1, y1 = c.box  # the placed copy keeps the source's shape (no stretch)
        assert abs((x1 - x0) / (y1 - y0) - size[0] / size[1]) < 0.01


@pytest.mark.parametrize("reshape", ["stretch", "cover"])
def test_remove_on_a_4_3_photo_keeps_the_edit_on_the_mask(tmp_path, monkeypatch, reshape):
    """The provider answers on ITS canvas (1536×1024 for a 4:3 upload). Whether it squashes
    or crops the upload to get there is undocumented; when it crops, stretching the answer
    back put the new content ~25 px off the mask — a seam. Sent already on the canvas,
    neither can move it. The fake is a perfect in-painter: it gives back what it was sent."""
    import math

    from PIL import ImageOps

    from navig_generate.media.lab import remove as remove_mod
    from navig_generate.media.lab.common import EDIT_CANVASES

    size = (800, 600)
    src = tmp_path / "p.png"
    _grid_photo(size).save(src)
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rectangle((100, 100, 300, 250), fill=255)
    mask.save(tmp_path / "m.png")

    class Gen:
        async def edit(self, image_path, prompt, mask_path=None):
            sent = Image.open(image_path).convert("RGB")
            w, h = sent.size
            canvas = min(EDIT_CANVASES, key=lambda cv: abs(math.log((cv[0] / cv[1]) / (w / h))))
            answer = sent.resize(canvas) if reshape == "stretch" else ImageOps.fit(sent, canvas)
            return _png_result(answer, tmp_path / "ans.png")

        async def close(self):
            return None

    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Gen())
    res = remove_mod.remove_object(src, tmp_path / "m.png", "x", out_dir=tmp_path, allow_cloud=True, ingest=False)
    out = np.asarray(Image.open(res.output).convert("RGB"), dtype="int16")
    ref = np.asarray(Image.open(src).convert("RGB"), dtype="int16")
    inside = (slice(100, 251), slice(100, 301))
    err = float(np.abs(out[inside] - ref[inside]).mean())
    assert err < 8, f"the new content is off the mask (mean error {err:.1f} levels)"
    assert res.outside_unchanged is True
    assert not any("centre-cropped" in n for n in res.notes)


def test_canvas_take_cover_fits_an_answer_of_another_shape_and_says_so():
    from navig_generate.media.lab.common import Canvas

    c = Canvas((800, 600))
    notes: list[str] = []
    back = c.take(Image.new("RGB", (1024, 1024), (1, 2, 3)), notes)
    assert back.size == (800, 600)
    assert notes and "centre-cropped" in notes[0]


def test_stamp_comment_claims_only_what_is_known():
    from navig_generate.media.lab.stamp import comment_for

    bare = comment_for(provider=None, prompt=None)
    assert "provider=" not in bare and "created=" not in bare   # no "unknown", no invented date
    assert "stamped=" in bare
    full = comment_for(provider="gemini_pro", prompt="a cat", created="2026-11-02")
    assert "provider=gemini_pro" in full and "created=2026-11-02" in full and "prompt-sha256=" in full


def test_stamp_reads_each_files_own_sidecar(tmp_path):
    if __import__("shutil").which("exiftool") is None:
        pytest.skip("needs the exiftool binary")
    import json

    from navig_generate.media.lab.stamp import _read as read_stamp
    from navig_generate.media.lab.stamp import prompt_hash, stamp

    a, b = tmp_path / "a.png", tmp_path / "b.png"
    Image.new("RGB", (32, 32), (200, 10, 10)).save(a)
    Image.new("RGB", (32, 32), (10, 10, 200)).save(b)
    (tmp_path / "a.json").write_text(json.dumps({"provider": "recraft", "prompt": "red square",
                                                 "created": "2026-11-02"}), encoding="utf-8")
    res = stamp([a, b])
    assert res.ok, res.to_dict()
    ea, eb = res.entries
    assert ea.from_sidecar is True and eb.from_sidecar is False
    ca, cb = read_stamp(a)["Comment"], read_stamp(b)["Comment"]
    assert "provider=recraft" in ca and f"prompt-sha256={prompt_hash('red square')}" in ca
    assert "created=2026-11-02" in ca
    assert "provider=" not in cb and "created=" not in cb      # b has no record: nothing claimed
    # What the command line says wins over the sidecar.
    stamp([a], provider="openai_gpt_image")
    assert "provider=openai_gpt_image" in read_stamp(a)["Comment"]


@pytest.mark.parametrize("command", ["product-set", "bg-swap"])
def test_generated_backdrops_on_a_4_3_photo_stay_in_place(tmp_path, monkeypatch, command):
    """Same trap as ``remove``: the provider crops a 4:3 upload to its own 3:2 canvas. The fake
    gives back what it was sent, so every backdrop pixel must land where it was."""
    import math

    from PIL import ImageOps

    from navig_generate.media.lab import bgswap, productset
    from navig_generate.media.lab.common import EDIT_CANVASES

    size = (800, 600)
    src = tmp_path / "p.png"
    pic = _grid_photo(size)
    pic.save(src)
    cut = pic.convert("RGBA")
    alpha = Image.new("L", size, 0)
    ImageDraw.Draw(alpha).rectangle((300, 200, 500, 400), fill=255)
    cut.putalpha(alpha)

    class Gen:
        async def remove_background(self, image_path):
            return _png_result(cut, None)

        async def edit(self, image_path, prompt, mask_path=None):
            sent = Image.open(image_path).convert("RGB")
            if mask_path:
                assert Image.open(mask_path).size == sent.size
            w, h = sent.size
            canvas = min(EDIT_CANVASES, key=lambda cv: abs(math.log((cv[0] / cv[1]) / (w / h))))
            return _png_result(ImageOps.fit(sent, canvas), None)

        async def close(self):
            return None

    import navig_generate.tools.image_generation as ig

    monkeypatch.setattr(ig, "ImageGenerator", lambda *a, **k: Gen())
    if command == "product-set":
        res = productset.product_set(src, ["marble"], out_dir=tmp_path, allow_cloud=True, ingest=False)
        output = res.shots[0].output
        assert res.ok
    else:
        res = bgswap.bg_swap(src, bg_prompt="marble", out_dir=tmp_path, allow_cloud=True, ingest=False)
        output = res.output
        assert res.subject_identical is True
    out = np.asarray(Image.open(output).convert("RGB"), dtype="int16")
    ref = np.asarray(pic, dtype="int16")
    backdrop = np.ones(size[::-1], bool)
    backdrop[170:431, 270:531] = False          # the subject and its soft rim
    err = float(np.abs(out - ref)[backdrop].mean())
    assert err < 8, f"the backdrop moved under the subject (mean error {err:.1f} levels)"
