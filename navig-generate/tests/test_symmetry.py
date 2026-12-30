"""`navig generate symmetry`: the pictures really are symmetrical, and the photo is never touched."""

from __future__ import annotations

import hashlib
import json

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("PIL")

from PIL import Image  # noqa: E402
from typer.testing import CliRunner  # noqa: E402

from navig_generate.media.lab import symmetry as sym  # noqa: E402
from navig_generate.media.lab.common import LabError  # noqa: E402

ONE_WAY = {"pinwheel"}  # rotational by design: no mirror axis


def _noise(w=300, h=200, seed=3) -> Image.Image:
    """Smooth random colour with no symmetry of its own."""
    small = np.random.default_rng(seed).integers(0, 255, (9, 12, 3), dtype="uint8")
    return Image.fromarray(small).resize((w, h), Image.Resampling.BICUBIC)


def _arr(img):
    return np.asarray(img, dtype="int16")


def _off(a, b) -> int:
    return int(np.abs(a - b).max())


@pytest.fixture
def photo(tmp_path):
    path = tmp_path / "lake.png"
    _noise().save(path)
    return path


@pytest.fixture
def run():
    from navig_generate.commands.generate import generate_app

    return lambda *a: CliRunner().invoke(generate_app, ["symmetry", *map(str, a)])


@pytest.mark.parametrize("effect", [e for e in sym.EFFECTS if e not in ONE_WAY])
@pytest.mark.parametrize("dials", [sym.Dials(), sym.Dials(at=(0.3, 0.7), angle=33, zoom=1.4, slide=0.3)])
def test_left_and_right_are_mirror_images(effect, dials):
    if effect == "mirror":
        dials = sym.replace(dials, side="right")
    a = _arr(sym.render(_noise(), effect, dials, size=160))
    assert _off(a, a[:, ::-1]) <= 1
    assert a.std() > 5  # a flat picture would pass every symmetry check


@pytest.mark.parametrize("effect", ["quad", "diagonal", "carpet", "tiles"])
def test_all_sides_effects_also_mirror_top_to_bottom(effect):
    a = _arr(sym.render(_noise(), effect, size=160))
    assert _off(a, a[::-1]) <= 1


@pytest.mark.parametrize("effect,count", [("kaleido", 4), ("star", 4), ("pinwheel", 4), ("infinity", 4)])
def test_a_quarter_turn_changes_nothing_with_four_segments(effect, count):
    a = _arr(sym.render(_noise(), effect, sym.Dials(count=count), size=160))
    assert _off(a, np.rot90(a)) <= 1


def test_hex_repeats_after_a_third_of_a_turn():
    a = sym.render(_noise(), "hex", size=400, smooth=1)
    turned = a.rotate(120, resample=Image.Resampling.BICUBIC)
    mid = slice(120, 280)
    diff = np.abs(_arr(a)[mid, mid] - _arr(turned)[mid, mid])
    assert diff.mean() < 3


@pytest.mark.parametrize("side,half", [("left", np.s_[:, :150]), ("right", np.s_[:, 150:]),
                                       ("top", np.s_[:100, :]), ("bottom", np.s_[100:, :])])
def test_mirror_keeps_the_side_it_was_asked_for(side, half):
    img = _noise()
    made = _arr(sym.render(img, "mirror", sym.Dials(side=side), size=300, smooth=1))
    assert _off(made[half], _arr(img)[half]) <= 1


def test_slide_moves_the_mirror_axis_to_another_part_of_the_photo():
    img = _noise()
    made = _arr(sym.render(img, "mirror", sym.Dials(slide=0.5), size=300, smooth=1))
    assert _off(made[:, 149], _arr(img)[:, 224]) <= 1  # half of the right half: 150 + 75


def test_no_empty_corners_when_the_lookup_leaves_the_photo():
    white = Image.new("RGB", (90, 60), "white")
    for effect in sym.EFFECTS:
        far = sym.Dials(at=(1, 0), angle=45, zoom=0.1, slide=1)
        assert _arr(sym.render(white, effect, far, size=64)).min() == 255, effect


def test_clear_pixels_do_not_bleed_their_hidden_colour():
    px = np.zeros((60, 60, 4), dtype="uint8")
    px[:, :30] = (200, 40, 40, 255)
    px[:, 30:] = (0, 255, 0, 0)
    got = _arr(sym.render(Image.fromarray(px, "RGBA"), "kaleido", size=128))
    seen = got[got[..., 3] > 20]
    assert len(seen) and seen[:, 1].max() <= 60


def test_variants_repeat_by_seed_and_show_every_side_first():
    a = sym.vary("mirror", sym.Dials(), 6, 1)
    assert [d.side for d in a[:4]] == ["left", "right", "top", "bottom"]
    slid = sym.vary("mirror", sym.Dials(), 8, 1)[4:]
    assert [d.side for d in slid] == ["left", "right", "top", "bottom"] and all(d.slide for d in slid)
    assert a == sym.vary("mirror", sym.Dials(), 6, 1) != sym.vary("mirror", sym.Dials(), 6, 2)
    assert len(sym.vary("quad", sym.Dials(), 2, 1)) == 2
    for effect in sym.EFFECTS:
        for d in sym.vary(effect, sym.Dials(), 30, 7):
            d.check()
            sym._count(sym.EFFECTS[effect], d)


@pytest.mark.parametrize("bad", [dict(at=(1.2, 0)), dict(zoom=0), dict(slide=2), dict(side="up"),
                                 dict(angle=float("nan")), dict(count=99)])
def test_impossible_dials_are_refused(bad):
    with pytest.raises(LabError):
        sym.render(_noise(), "kaleido", sym.Dials(**bad), size=64)


def test_keeps_the_colour_profile_and_drops_the_location(tmp_path):
    from PIL import ImageCms

    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    exif = Image.Exif()
    exif.get_ifd(0x8825)[1] = "N"
    exif[0x010E] = "home"
    src = tmp_path / "p.jpg"
    _noise().save(src, icc_profile=profile, exif=exif)
    [res] = sym.symmetry(src, ["mirror"], size=128)
    with Image.open(res.output) as im:
        assert im.info.get("icc_profile") == profile
        assert not im.getexif()


def test_cli_writes_pictures_and_overview_beside_an_untouched_photo(run, photo):
    before = hashlib.sha256(photo.read_bytes()).hexdigest()
    res = run(photo, "-e", "mirror,hex", "-n", 2, "--size", 96, "--json")
    assert res.exit_code == 0, res.output
    got = json.loads(res.output)
    assert len(got["pictures"]) == 4 and not got["failed"]
    assert got["pictures"][1]["recipe"] == "-e mirror --side right"
    assert Image.open(got["sheet"]).width > 400
    assert hashlib.sha256(photo.read_bytes()).hexdigest() == before


def test_cli_recipe_makes_the_same_picture_again(run, photo, tmp_path):
    first = json.loads(run(photo, "-e", "kaleido", "-n", 2, "--size", 96, "--png", "--json").output)["pictures"][1]
    again = json.loads(run(photo, *first["recipe"].split(), "--size", 96, "--png", "--json",
                           "-o", tmp_path / "again").output)["pictures"][0]
    assert _off(_arr(Image.open(first["output"])), _arr(Image.open(again["output"]))) == 0


def test_cli_does_not_fold_its_own_pictures_again(run, photo):
    assert run(photo.parent, "-e", "quad,mirror", "--size", 96).exit_code == 0
    again = json.loads(run(photo.parent, "-e", "quad", "--size", 96, "--json").output)
    assert [p["source"] for p in again["pictures"]] == [str(photo)]


def test_cli_one_broken_photo_does_not_stop_the_batch(run, photo):
    (photo.parent / "broken.jpg").write_bytes(b"not a picture")
    res = run(photo.parent, "-e", "quad", "--size", 96, "--json")
    got = json.loads(res.output)
    assert res.exit_code == 1 and len(got["pictures"]) == 1 and len(got["failed"]) == 1


@pytest.mark.parametrize("args", [(), ("PHOTO", "-e", "nope"), ("PHOTO", "--at", "middle"),
                                  ("PHOTO", "--size", "5"), ("PHOTO", "--shape", "round")])
def test_cli_usage_errors_exit_2(run, photo, args):
    assert run(*[photo if a == "PHOTO" else a for a in args]).exit_code == 2
