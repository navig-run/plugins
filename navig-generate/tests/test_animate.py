"""`navig generate animate` — key, align, time and encode; generation with a fake provider.

Synthetic frames only (a figure painted on flat green), no network.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from navig_generate.media.lab import animate as A
from navig_generate.media.lab.common import LabError


def paint(dx: int = 0, mouth: bool = False, size=(200, 240)) -> Image.Image:
    """A figure on #00FF00 — a model's pose paint, shifted ``dx`` px like a re-paint drifts."""
    img = Image.new("RGB", size, (0, 255, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((70 + dx, 30, 130 + dx, 90), fill=(200, 60, 50))           # head
    d.rectangle((60 + dx, 95, 140 + dx, 230), fill=(30, 40, 70))          # body
    d.rectangle((60 + dx, 95, 64 + dx, 230), fill=(60, 170, 70))          # a green-spilled rim
    if mouth:
        d.ellipse((92 + dx, 70, 108 + dx, 82), fill=(20, 0, 0))
    return img


def gif_frames(path: Path) -> list[Image.Image]:
    im = Image.open(path)
    out = []
    for i in range(im.n_frames):
        im.seek(i)
        out.append(im.convert("RGBA").copy())
    return out


def test_key_green_clears_the_background_and_pulls_spill():
    cut = A.key_green(paint())
    a = np.asarray(cut)
    assert a[5, 5, 3] == 0                      # flat green → transparent
    assert a[150, 100, 3] == 255                # body stays solid
    rim = a[150, 62]
    assert rim[1] <= (int(rim[0]) + int(rim[2])) / 2 + 1  # green capped at the red/blue mean


def test_looks_keyed_only_for_green_paints():
    assert A.looks_keyed(paint())
    assert not A.looks_keyed(Image.new("RGB", (50, 50), (240, 240, 240)))


def test_align_undoes_the_drift_between_paints():
    base, drifted = A.key_green(paint()), A.key_green(paint(dx=12))
    _, offsets = A.align([base, drifted])
    assert offsets[0] == (0, 0)
    dy, dx = offsets[1]
    assert abs(dx + 12) <= 1 and abs(dy) <= 1


def test_plan_preset_and_custom_pose():
    poses, steps = A.plan("talk", ["wink=one eye closed"], None, 100)
    assert list(poses)[:4] == ["neutral", "open", "mid", "blink"] and "wink" in poses
    assert ("wink", 300) in steps                # an extra pose is played, not paid for and dropped


@pytest.mark.parametrize("specs,msg", [
    (["noequals"], "name=instruction"),
    (["../x=y"], "letters, digits"),
])
def test_bad_poses_are_named(specs, msg):
    with pytest.raises(LabError, match=msg):
        A.parse_poses(specs)


def test_timeline_must_name_drawn_poses():
    with pytest.raises(LabError, match="not drawn"):
        A.parse_timeline("neutral:100,ghost:100", ["neutral"], 100)
    assert A.parse_timeline("a:50,b", ["a", "b"], 90) == [("a", 50), ("b", 90)]


def test_frames_folder_builds_a_looping_transparent_gif(tmp_path):
    folder = tmp_path / "hero.frames"
    folder.mkdir()
    paint().save(folder / "neutral.png")
    paint(dx=6, mouth=True).save(folder / "open.png")
    res = A.animate(frames=folder, timeline="neutral:300,open:120,neutral:200", width=60)
    out = Path(res.output)
    assert out.suffix == ".gif" and res.billed_edits == 0
    im = Image.open(out)
    assert im.n_frames == 3 and im.info.get("loop") == 0
    frames = gif_frames(out)
    assert frames[0].width == 60             # --width shrinks (never enlarges)
    assert frames[0].getpixel((0, 0))[3] == 0    # transparent corner
    # Aligned: the head sits at the same x in both drawings despite the 6 px drift.
    cols = [np.where(np.asarray(f)[..., 3].any(axis=0))[0] for f in frames[:2]]
    assert abs(int(cols[0][0]) - int(cols[1][0])) <= 1


def test_webp_on_a_colour_keeps_every_step(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    paint().save(folder / "a.png")
    paint(mouth=True).save(folder / "b.png")
    res = A.animate(frames=folder, timeline="a:100,b:100,a:100", bg="#102030",
                    out=tmp_path / "x.webp", width=0)
    im = Image.open(res.output)
    assert im.format == "WEBP" and getattr(im, "n_frames", 1) >= 2
    assert im.convert("RGB").getpixel((1, 1)) == pytest.approx((16, 32, 48), abs=6)


def test_dry_run_counts_billed_edits_and_needs_no_consent(tmp_path):
    ref = tmp_path / "ref.png"
    paint().save(ref)
    res = A.animate(reference=ref, preset="reporter", dry_run=True)
    assert res.dry_run and res.billed_edits == 4 and res.output is None
    with pytest.raises(LabError, match="allow cloud"):
        A.animate(reference=ref, preset="reporter")


def test_exactly_one_source_and_a_gemini_provider(tmp_path):
    with pytest.raises(LabError, match="exactly one"):
        A.animate()
    ref = tmp_path / "r.png"
    paint().save(ref)
    with pytest.raises(LabError, match="reference-image model"):
        A.animate(reference=ref, provider="recraft", allow_cloud=True)


def test_generation_edits_the_same_reference_per_pose(tmp_path, monkeypatch):
    """Every pose is an edit of the ORIGINAL reference, and the paints are kept for re-timing."""
    calls: list[tuple[str, str]] = []

    class Fake:
        def __init__(self, *_a, **_k):
            pass

        async def edit(self, image_path, prompt, provider=None):
            calls.append((image_path, prompt))
            buf = io.BytesIO()
            paint(mouth="mouth clearly open" in prompt).save(buf, "PNG")

            class R:
                b64_data = __import__("base64").b64encode(buf.getvalue()).decode()
            return R()

        async def close(self):
            pass

    import navig_generate.tools.image_generation as ig
    monkeypatch.setattr(ig, "ImageGenerator", Fake)
    monkeypatch.setattr(ig.ImageGenerationConfig, "from_env", classmethod(lambda cls: None))
    ref = tmp_path / "kai.png"
    paint().save(ref)
    res = A.animate(reference=ref, preset="talk", allow_cloud=True, ingest=False)
    assert len(calls) == 4 and {c[0] for c in calls} == {str(ref)}
    assert all("flat pure green" in c[1] for c in calls)
    folder = Path(res.frames_dir)
    assert sorted(p.stem for p in folder.glob("*.png")) == ["blink", "mid", "neutral", "open"]
    saved = json.loads((folder / A.MANIFEST).read_text(encoding="utf-8"))
    assert saved["timeline"][0] == ["neutral", 360]
    # Re-time for free from the kept frames.
    again = A.animate(frames=folder, out=tmp_path / "again.gif")
    # Pillow merges identical consecutive frames, so the loop LENGTH is the invariant.
    im = Image.open(again.output)
    total = 0
    for i in range(im.n_frames):
        im.seek(i)
        total += im.info["duration"]
    assert total == sum(ms for _, ms in saved["timeline"])


def test_a_402_says_the_account_is_out_of_credit():
    assert "no credit" in A._explain(RuntimeError("Client error '402 Payment Required'"))


def test_explain_drops_the_httpx_docs_tail_and_knows_replicate_credit():
    raw = RuntimeError("Client error '402 Payment Required' for url 'https://x'\n"
                       "For more information check: https://developer.mozilla.org/402")
    line = A._explain(raw)
    assert "mozilla" not in line and "no credit" in line and "kontext" in line
    assert "no credit" in A._explain(RuntimeError("kontext failed (402): Insufficient credit"))


def test_every_pose_failing_the_same_way_reads_once_and_leaves_no_empty_folder(tmp_path, monkeypatch):
    class Broke:
        def __init__(self, *_a, **_k):
            pass

        async def edit(self, *_a, **_k):
            raise RuntimeError("kontext failed (402): Insufficient credit")

        async def close(self):
            pass

    import navig_generate.tools.image_generation as ig
    monkeypatch.setattr(ig, "ImageGenerator", Broke)
    monkeypatch.setattr(ig.ImageGenerationConfig, "from_env", classmethod(lambda cls: None))
    ref = tmp_path / "r.png"
    paint().save(ref)
    out = tmp_path / "x.gif"
    with pytest.raises(LabError) as err:
        A.animate(reference=ref, preset="talk", out=out, allow_cloud=True, ingest=False)
    assert str(err.value).startswith("every pose failed") and str(err.value).count("Insufficient") == 1
    assert not out.with_name("x.frames").exists()


def test_kontext_edit_uploads_the_source_then_polls_to_the_output(tmp_path, monkeypatch):
    """The Kontext provider: Files API upload → prediction keeping the aspect → poll → URL."""
    import asyncio

    import navig_generate.tools.image_generation as ig

    sent: list[tuple[str, str, object]] = []

    class Resp:
        def __init__(self, body, code=200):
            self._b, self.status_code = body, code

        def json(self):
            return self._b

    class Client:
        async def post(self, url, headers=None, files=None, json=None):
            sent.append(("POST", url, json or files))
            if url.endswith("/files"):
                return Resp({"urls": {"get": "https://files/src"}})
            return Resp({"status": "processing", "urls": {"get": "https://pred/1"}}, 201)

        async def get(self, url, headers=None):
            sent.append(("GET", url, None))
            return Resp({"status": "succeeded", "output": "https://out/frame.png"})

    gen = ig.ImageGenerator(ig.ImageGenerationConfig(replicate_api_key="t"))

    async def client():
        return Client()
    gen._get_client = client  # type: ignore[method-assign]
    monkeypatch.setattr(ig.asyncio, "sleep", _no_sleep)
    src = tmp_path / "s.png"
    paint().save(src)
    made = asyncio.run(gen.edit(str(src), "mouth open", provider=ig.ImageProvider.KONTEXT))
    assert made.url == "https://out/frame.png" and made.provider is ig.ImageProvider.KONTEXT
    pred = sent[1]
    assert "flux-kontext" in pred[1]
    assert pred[2]["input"]["input_image"] == "https://files/src"
    assert pred[2]["input"]["aspect_ratio"] == "match_input_image"
    assert sent[2] == ("GET", "https://pred/1", None)
    with pytest.raises(ValueError, match="mask"):
        asyncio.run(gen.edit(str(src), "x", mask_path=str(src), provider=ig.ImageProvider.KONTEXT))


async def _no_sleep(_seconds, *_a, **_k):
    return None


def leaky(size=(200, 240)) -> Image.Image:
    """A paint where the model used the key green ON the character (a green face)."""
    img = paint(size=size)
    ImageDraw.Draw(img).rectangle((75, 110, 125, 200), fill=(0, 255, 0))
    return img


def test_green_leak_measures_green_painted_on_the_character():
    assert A.green_leak(paint()) < 0.005
    assert A.green_leak(leaky()) > A.LEAK_LIMIT


def test_a_green_faced_paint_is_painted_again_and_billed(tmp_path, monkeypatch):
    tries: dict[str, int] = {}

    class Fake:
        def __init__(self, *_a, **_k):
            pass

        async def edit(self, image_path, prompt, provider=None):
            key = "blink" if "eyes closed" in prompt else prompt
            tries[key] = tries.get(key, 0) + 1
            img = leaky() if key == "blink" and tries[key] == 1 else paint()
            buf = io.BytesIO()
            img.save(buf, "PNG")

            class R:
                b64_data = __import__("base64").b64encode(buf.getvalue()).decode()
            return R()

        async def close(self):
            pass

    import navig_generate.tools.image_generation as ig
    monkeypatch.setattr(ig, "ImageGenerator", Fake)
    monkeypatch.setattr(ig.ImageGenerationConfig, "from_env", classmethod(lambda cls: None))
    ref = tmp_path / "r.png"
    paint().save(ref)
    res = A.animate(reference=ref, preset="talk", out=tmp_path / "t.gif", allow_cloud=True, ingest=False)
    assert tries["blink"] == 2 and res.billed_edits == 5
    assert any("blink: green on the character" in n for n in res.notes)
    kept = Image.open(Path(res.frames_dir) / "blink.png").convert("RGB")
    assert A.green_leak(kept) <= A.LEAK_LIMIT


TEAL = (60, 175, 150)


def figure_on(bg, body=(30, 40, 70), size=(200, 240)) -> Image.Image:
    """A figure (red head, ``body`` torso) on a flat ``bg``."""
    img = Image.new("RGB", size, bg)
    d = ImageDraw.Draw(img)
    d.ellipse((70, 30, 130, 90), fill=(200, 60, 50))
    d.rectangle((60, 95, 140, 230), fill=body)
    return img


def test_a_green_character_gets_a_blue_screen_and_others_keep_green():
    grey = (208, 208, 208)
    assert A.choose_screen(figure_on(grey, body=TEAL)) == "blue"
    assert A.choose_screen(figure_on(grey)) == "green"
    assert A.choose_screen(paint()) == "green"  # a green-screen reference: rim spill is not the character


def test_blue_screen_keys_out_and_keeps_teal_teal():
    img = figure_on((32, 117, 207), body=TEAL)
    assert A.screen_of(img) == "blue" and A.looks_keyed(img)
    a = np.asarray(A.to_cutout(img))
    assert a[5, 5, 3] == 0                          # a model's lighter blue → fully transparent
    assert tuple(a[150, 100]) == (*TEAL, 255)       # teal body untouched (green keying turned it blue)
    glossy = figure_on((0, 255, 0), body=(40, 90, 60))   # green bounce on a dark glossy surface
    g = np.asarray(A.key_green(glossy))[150, 100]
    assert g[1] <= (int(g[0]) + int(g[2])) / 2 + 1       # still despilled on a green screen


def test_a_cutout_reference_is_measured_by_its_alpha():
    cut = Image.new("RGBA", (200, 240), (0, 0, 0, 0))
    ImageDraw.Draw(cut).rectangle((40, 40, 160, 220), fill=(*TEAL, 255))
    assert A.choose_screen(cut) == "blue"


def test_a_green_character_is_painted_on_blue_without_pointless_repaints(tmp_path, monkeypatch):
    prompts: list[str] = []

    class Fake:
        def __init__(self, *_a, **_k):
            pass

        async def edit(self, image_path, prompt, provider=None):
            prompts.append(prompt)
            buf = io.BytesIO()
            figure_on((32, 117, 207), body=TEAL).save(buf, "PNG")

            class R:
                b64_data = __import__("base64").b64encode(buf.getvalue()).decode()
            return R()

        async def close(self):
            pass

    import navig_generate.tools.image_generation as ig
    monkeypatch.setattr(ig, "ImageGenerator", Fake)
    monkeypatch.setattr(ig.ImageGenerationConfig, "from_env", classmethod(lambda cls: None))
    ref = tmp_path / "robot.png"
    figure_on((208, 208, 208), body=TEAL).save(ref)
    res = A.animate(reference=ref, preset="wave", out=tmp_path / "w.gif", allow_cloud=True, ingest=False)
    assert prompts and all("blue colour (#0000FF)" in p for p in prompts)
    assert res.billed_edits == 3 and len(prompts) == 3      # no re-paints
    assert any("screen: blue" in n for n in res.notes)
    saved = json.loads((Path(res.frames_dir) / A.MANIFEST).read_text(encoding="utf-8"))
    assert saved["screen"] == "blue"
    last = gif_frames(Path(res.output))[0]
    assert last.getpixel((2, 2))[3] == 0                    # background keyed out


def test_character_defaults_to_kontext_for_one_reference_and_refuses_several(tmp_path, monkeypatch):
    from navig_generate.media.lab import character as C

    refs = []
    for i in range(2):
        refs.append(tmp_path / f"r{i}.png")
        figure_on((208, 208, 208)).save(refs[-1])
    with pytest.raises(LabError, match="kontext takes one reference"):
        C.character("in a diner", refs, allow_cloud=True, provider="kontext")


def test_a_custom_timeline_paints_only_the_poses_it_plays():
    poses, steps = A.plan("talk", ["cheer=both arms up"], "neutral:500,cheer:300", 140)
    assert list(poses) == ["neutral", "cheer"]          # not open/mid/blink from the default preset
    assert steps == [("neutral", 500), ("cheer", 300)]


CRIMSON = (222, 49, 134)  # what FLUX Kontext painted when asked for magenta (2026-12-13)


def test_a_speck_in_a_corner_does_not_stretch_the_crop(tmp_path):
    img = paint()
    img.putpixel((0, 0), (40, 150, 40))       # a darker corner of an uneven screen
    img.putpixel((199, 239), (40, 150, 40))
    cut = A.to_cutout(img)
    assert cut.getchannel("A").getpixel((0, 0)) == 0
    box = cut.getchannel("A").point(lambda v: 255 if v > 8 else 0).getbbox()
    assert box[0] >= 50 and box[1] >= 20         # the figure, not the whole canvas
    assert np.asarray(cut)[150, 62, 3] > 0        # the rim beside the body stays


def test_an_off_target_flat_colour_is_still_keyed_but_a_studio_grey_is_not():
    cut = A.to_cutout(figure_on(CRIMSON))
    a = np.asarray(cut)
    assert a[5, 5, 3] == 0 and a[150, 100, 3] == 255
    assert A.is_keyable(figure_on(CRIMSON))
    assert A.flat_chroma(figure_on((208, 208, 208))) is None   # a grey backdrop stays a picture
    assert np.asarray(A.to_cutout(figure_on((208, 208, 208))))[5, 5, 3] == 255


def test_a_floor_shadow_in_the_backdrop_hue_is_cleared_and_the_body_kept():
    img = figure_on(CRIMSON)
    ImageDraw.Draw(img).ellipse((30, 222, 170, 238), fill=(140, 31, 84))  # a darker crimson floor shadow
    ImageDraw.Draw(img).rectangle((60, 95, 140, 230), fill=(30, 40, 70))  # the body stands on it
    a = np.asarray(A.to_cutout(img))
    assert a[232, 40, 3] == 0                     # shadow beside the feet: gone
    assert a[150, 100, 3] == 255                  # body: kept


def test_a_paint_on_no_flat_colour_counts_as_failed_and_is_painted_again(tmp_path, monkeypatch):
    tries = {"n": 0}

    def noisy() -> Image.Image:
        rng = np.random.default_rng(1)
        return Image.fromarray(rng.integers(0, 255, (240, 200, 3), dtype="uint8"), "RGB")

    class Fake:
        def __init__(self, *_a, **_k):
            pass

        async def edit(self, image_path, prompt, provider=None):
            tries["n"] += 1
            img = noisy() if tries["n"] == 1 else paint()
            buf = io.BytesIO()
            img.save(buf, "PNG")

            class R:
                b64_data = __import__("base64").b64encode(buf.getvalue()).decode()
            return R()

        async def close(self):
            pass

    import navig_generate.tools.image_generation as ig
    monkeypatch.setattr(ig, "ImageGenerator", Fake)
    monkeypatch.setattr(ig.ImageGenerationConfig, "from_env", classmethod(lambda cls: None))
    ref = tmp_path / "r.png"
    paint().save(ref)
    res = A.animate(reference=ref, preset=None, pose_specs=["neutral=calm"], out=tmp_path / "t.gif",
                    allow_cloud=True, ingest=False)
    assert tries["n"] == 2 and res.billed_edits == 2
    assert any("no flat colour" in n and "painted again" in n for n in res.notes)


def test_preset_none_paints_only_your_poses():
    poses, steps = A.plan("none", ["cheer=both arms up", "rest=arms down"], None, 140)
    assert list(poses) == ["cheer", "rest"] and steps == [("cheer", 140), ("rest", 140)]
    with pytest.raises(LabError, match="--list-presets"):
        A.plan("none", [], None, 140)


@pytest.mark.parametrize("name", ["think", "cheer", "point"])
def test_new_presets_play_only_their_own_poses(name):
    poses, steps = A.plan(name, [], None, 140)
    assert set(n for n, _ in steps) == set(A.PRESETS[name]["poses"]) == set(poses)


def test_a_described_character_lands_where_navig_was_run_not_in_the_space(tmp_path, monkeypatch):
    here, space = tmp_path / "here", tmp_path / "space"
    here.mkdir()
    space.mkdir()
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(here))
    monkeypatch.chdir(space)                       # navig chdir's into the active space
    res = A.animate(description="a teal robot", dry_run=True)
    assert Path(res.frames_dir).parent == here.resolve()


def test_dry_run_prices_the_run_and_quality_max_doubles_it(monkeypatch):
    monkeypatch.delenv("KONTEXT_MODEL", raising=False)
    import navig_generate.tools.image_generation as ig
    monkeypatch.setattr(ig, "_config_get", lambda *k: None)
    std = A.animate(description="a fox", preset="cheer", dry_run=True)
    mx = A.animate(description="a fox", preset="cheer", dry_run=True, quality="max")
    assert std.billed_edits == 4 and std.est_cost_usd == 0.16
    assert mx.est_cost_usd == 0.32
    monkeypatch.setenv("KONTEXT_MODEL", "someone/other-model")   # a price we don't know: say nothing
    assert A.animate(description="a fox", preset="cheer", dry_run=True).est_cost_usd is None
    with pytest.raises(LabError, match="--provider kontext"):
        A.animate(description="a fox", dry_run=True, quality="max", provider="gemini_pro")
    with pytest.raises(LabError, match="--quality must be"):
        A.animate(description="a fox", dry_run=True, quality="ultra")


def test_quality_max_reaches_the_kontext_model(tmp_path, monkeypatch):
    seen = []

    class Cfg:
        kontext_model = "black-forest-labs/flux-kontext-pro"

    class Fake:
        def __init__(self, *_a, **_k):
            self.config = Cfg()

        async def edit(self, image_path, prompt, provider=None):
            seen.append(self.config.kontext_model)
            buf = io.BytesIO()
            paint().save(buf, "PNG")

            class R:
                b64_data = __import__("base64").b64encode(buf.getvalue()).decode()
            return R()

        async def close(self):
            pass

    import navig_generate.tools.image_generation as ig
    monkeypatch.setattr(ig, "ImageGenerator", Fake)
    monkeypatch.setattr(ig.ImageGenerationConfig, "from_env", classmethod(lambda cls: None))
    ref = tmp_path / "r.png"
    paint().save(ref)
    res = A.animate(reference=ref, preset=None, pose_specs=["neutral=calm"], out=tmp_path / "t.gif",
                    allow_cloud=True, ingest=False, quality="max")
    assert seen == ["black-forest-labs/flux-kontext-max"] and res.est_cost_usd == 0.08
    assert json.loads((Path(res.frames_dir) / A.MANIFEST).read_text())["quality"] == "max"
