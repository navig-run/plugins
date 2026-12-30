"""`navig generate app-icons` — composing a desktop icon set from several SVG drawings.

The renderer (the app's Tauri CLI) is replaced by a fake that paints each frame a colour
that names its source, so every test can say which drawing a frame was cut from.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from navig_generate.media import app_icons  # noqa: E402

COLOURS = {"icon": (255, 0, 0, 255), "small": (0, 255, 0, 255),
           "macos": (0, 0, 255, 255), "tray": (255, 255, 0, 255)}


def _spec(tmp_path: Path, keys=("icon", "small", "macos", "tray")) -> Path:
    src = tmp_path / "source"
    src.mkdir()
    for k in keys:
        (src / f"{k}.svg").write_text(f'<svg xmlns="http://www.w3.org/2000/svg" data-k="{k}"/>', encoding="utf-8")
    spec = src / "icons.json"
    spec.write_text(json.dumps({"output": "..", "sources": {k: f"{k}.svg" for k in keys}}), encoding="utf-8")
    return spec


def _fake_render(calls: list):
    def render(svg: Path, sizes: list[int], workdir: Path) -> dict[int, Path]:
        calls.append((svg.stem, list(sizes)))
        out = {}
        for s in sizes:
            p = workdir / f"{svg.stem}-{s}.png"
            Image.new("RGBA", (s, s), COLOURS[svg.stem]).save(p)
            out[s] = p
        return out
    return render


def _colour(im: Image.Image) -> tuple:
    return im.convert("RGBA").getpixel((0, 0))


def test_every_file_and_frame_is_written_and_read_back(tmp_path):
    spec = app_icons.load_spec(_spec(tmp_path))
    app_icons.build(spec, _fake_render([]))

    with Image.open(tmp_path / "icon.ico") as ico:
        assert sorted(w for w, _ in ico.ico.sizes()) == list(app_icons.ICO_SIZES)
    types = app_icons.read_icns_types(tmp_path / "icon.icns")
    assert {t.decode(): (s, s) for t, s in app_icons.ICNS_TYPES} == types
    for name, size in app_icons.PNG_OUTPUTS.items():
        assert Image.open(tmp_path / name).size == (size, size)
    assert Image.open(tmp_path / "tray-icon.png").size == (32, 32)


def test_each_frame_comes_from_the_drawing_meant_for_it(tmp_path):
    spec = app_icons.load_spec(_spec(tmp_path))
    app_icons.build(spec, _fake_render([]))

    ico = Image.open(tmp_path / "icon.ico")
    for size, want in ((16, "small"), (32, "small"), (48, "icon"), (256, "icon")):
        ico.size = (size, size)
        assert _colour(ico.copy()) == COLOURS[want], size
    assert _colour(Image.open(tmp_path / "32x32.png")) == COLOURS["small"]
    assert _colour(Image.open(tmp_path / "128x128.png")) == COLOURS["icon"]
    assert _colour(Image.open(tmp_path / "tray-icon.png")) == COLOURS["tray"]

    # macOS: the simplified mark at 16/32px, the Apple-grid tile above.
    data = (tmp_path / "icon.icns").read_bytes()
    by_type, i = {}, 8
    while i < len(data):
        t, n = data[i:i + 4], struct.unpack(">I", data[i + 4:i + 8])[0]
        by_type[t] = data[i + 8:i + n]
        i += n
    import io
    assert _colour(Image.open(io.BytesIO(by_type[b"icp4"]))) == COLOURS["small"]
    assert _colour(Image.open(io.BytesIO(by_type[b"ic10"]))) == COLOURS["macos"]


def test_one_drawing_is_enough(tmp_path):
    spec = app_icons.load_spec(_spec(tmp_path, keys=("icon",)))
    calls: list = []
    app_icons.build(spec, _fake_render(calls))
    assert [c[0] for c in calls] == ["icon"]  # each source rendered once, all sizes in one call
    assert not (tmp_path / "tray-icon.png").exists()


def test_dry_run_writes_nothing(tmp_path):
    spec = app_icons.load_spec(_spec(tmp_path))
    res = app_icons.build(spec, None, dry_run=True)  # type: ignore[arg-type]
    assert {r["file"] for r in res.written} >= {"icon.ico", "icon.icns", "tray-icon.png"}
    assert not list(tmp_path.glob("*.ico"))


def test_a_bad_frame_leaves_the_existing_set_untouched(tmp_path):
    spec = app_icons.load_spec(_spec(tmp_path))
    (tmp_path / "icon.ico").write_bytes(b"previous")

    def wrong_size(svg, sizes, workdir):
        out = {}
        for s in sizes:
            p = workdir / f"{svg.stem}-{s}.png"
            Image.new("RGBA", (s + 1, s + 1)).save(p)
            out[s] = p
        return out

    with pytest.raises(RuntimeError, match="expected"):
        app_icons.build(spec, wrong_size)
    assert (tmp_path / "icon.ico").read_bytes() == b"previous"


@pytest.mark.parametrize("sources, message", [
    ({"small": "small.svg"}, "sources.icon"),
    ({"icon": "icon.svg", "favicon": "icon.svg"}, "unknown source"),
    ({"icon": "missing.svg"}, "does not exist"),
    ({"icon": "icon.png"}, "must be an SVG"),
])
def test_unusable_specs_are_refused_with_the_reason(tmp_path, sources, message):
    (tmp_path / "icon.svg").write_text("<svg/>", encoding="utf-8")
    (tmp_path / "icon.png").write_bytes(b"x")
    (tmp_path / "small.svg").write_text("<svg/>", encoding="utf-8")
    spec = tmp_path / "icons.json"
    spec.write_text(json.dumps({"sources": sources}), encoding="utf-8")
    with pytest.raises(app_icons.IconSpecError, match=message):
        app_icons.load_spec(spec)


def test_cli_dry_run_lists_the_set_and_a_bad_spec_exits_2(tmp_path):
    pytest.importorskip("numpy")  # the verb shares Image Lab's extra check
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app

    r = CliRunner()
    res = r.invoke(generate_app, ["app-icons", str(_spec(tmp_path)), "--dry-run", "--json"])
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["dry_run"] is True
    assert {f["file"] for f in out["files"]} == {*app_icons.PNG_OUTPUTS, "icon.ico", "icon.icns", "tray-icon.png"}

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"sources": {}}), encoding="utf-8")
    res = r.invoke(generate_app, ["app-icons", str(bad)])
    assert res.exit_code == 2
    assert "sources.icon" in res.output
