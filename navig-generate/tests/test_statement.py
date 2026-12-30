"""``navig generate statement`` — the overlay contract, and the CLI's edges.

The transform (``*red word*`` → colour-split markers) is unit-tested directly;
the render is exercised end-to-end on a real spec (Druk/Fira fall back rather
than fail, so a fontless box still produces a PNG — the byte-parity run against
the channel's original renderer is the strong evidence and lives in the PR
notes, run on a machine with the channel's fonts).
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_generate.commands.generate import generate_app as standalone_app
from navig_generate.statement import FLOOR, H, HUD_TOP, SPLIT, W, prepare_line, scanlines

runner = CliRunner()
PIL = pytest.importorskip("PIL", reason="Pillow not installed")

# The eviction helper the guard prescribes — `tests.fixtures.module_eviction.evicted_modules`
# — cannot be imported BY NAME from a plugin suite: pytest puts this plugin's rootdir first
# on sys.path, so bare `tests` resolves to the plugin's OWN test package, which has no
# `fixtures` (measured: ModuleNotFoundError), and `core/tests` is not a package at all (no
# `tests/__init__.py`). Reach the one shared implementation by file path instead of copying
# it; tests/quality/test_sys_modules_eviction.py keeps raw `delitem(sys.modules, …)` out of
# this file and only the helper itself may contain it.
_HELPER = (
    Path(__file__).resolve().parents[3] / "core" / "tests" / "fixtures" / "module_eviction.py"
)
_spec = importlib.util.spec_from_file_location("_navig_eviction_fixture", _HELPER)
assert _spec and _spec.loader, f"shared eviction helper not found: {_HELPER}"
_eviction = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_eviction)
evicted_modules = _eviction.evicted_modules

SPEC = {
    "line": "You are not supposed to *see this*",
    "sub": "266 of 268 cities have never been claimed.",
    "tag": "Outpost",
    "size": 86,
    "bip": True,
}


# ── the transform ────────────────────────────────────────────────────────────
def test_prepare_line_turns_red_markers_into_split_parts():
    out = prepare_line(SPEC)
    assert out["line"].count(SPLIT) == 2, out["line"]
    assert "*" not in out["line"]
    # alternating parts: prefix / red segment / (trailing marker becomes empty)
    parts = out["line"].split(SPLIT)
    assert parts[0] == "You are not supposed to "
    assert parts[1] == "see this"
    assert parts[2] == ""


def test_prepare_line_handles_plain_and_empty_lines():
    assert prepare_line({"line": "Plain"})["line"] == "Plain"
    assert prepare_line({}).get("line") == ""


# ── render + CLI ─────────────────────────────────────────────────────────────
def _write_spec(tmp_path: Path, spec: dict) -> Path:
    p = tmp_path / "spec.json"
    p.write_text(json.dumps(spec), encoding="utf-8")
    return p


def test_render_produces_a_full_frame(tmp_path: Path):
    from navig_generate.statement import render

    out = tmp_path / "out.png"
    path = render(prepare_line(SPEC), out, mark=None)
    assert path == out and out.is_file()
    from PIL import Image

    with Image.open(out) as im:
        assert im.size == (W, H)


def test_red_segments_change_the_output(tmp_path: Path):
    from navig_generate.statement import render

    a, b = tmp_path / "a.png", tmp_path / "b.png"
    render(prepare_line({"line": "A *RED* B", "hud": False, "grid": False}), a, None)
    render(prepare_line({"line": "A RED B", "hud": False, "grid": False}), b, None)
    assert a.read_bytes() != b.read_bytes(), "the colour split must change pixels"


def test_cli_writes_the_png(tmp_path: Path):
    spec = _write_spec(tmp_path, SPEC)
    out = tmp_path / "sub" / "out.png"
    res = runner.invoke(standalone_app,
                        ["statement", str(spec), str(out), "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["size"] == [1080, 1920]
    assert Path(payload["out"]).is_file()


def test_cli_missing_spec_exits_2(tmp_path: Path):
    res = runner.invoke(standalone_app,
                        ["statement", str(tmp_path / "nope.json"), str(tmp_path / "o.png")])
    assert res.exit_code == 2


def test_cli_bad_json_exits_2(tmp_path: Path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    res = runner.invoke(standalone_app, ["statement", str(bad), str(tmp_path / "o.png")])
    assert res.exit_code == 2
    assert "JSON" in res.output


def test_cli_non_object_spec_exits_2(tmp_path: Path):
    lst = tmp_path / "list.json"
    lst.write_text("[1, 2]", encoding="utf-8")
    res = runner.invoke(standalone_app, ["statement", str(lst), str(tmp_path / "o.png")])
    assert res.exit_code == 2


def test_scanlines_layer_is_the_right_size(tmp_path: Path):
    p = tmp_path / "scan.png"
    scanlines(p)
    from PIL import Image

    with Image.open(p) as im:
        assert im.size == (W, H)
        assert im.getpixel((0, 0))[3] > 0  # period=4 → a line at y=0


# ── fonts ────────────────────────────────────────────────────────────────────
def test_missing_fonts_names_an_absent_face(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from navig_generate import statement

    monkeypatch.setattr(statement, "DRUK", str(tmp_path / "nope.otf"))
    assert "Druk-Medium.otf" in statement.missing_fonts()


def test_cli_warns_and_still_renders_when_a_face_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A non-fallback face missing: warn (parity lost) but exit 0 with a PNG."""
    from navig_generate import statement

    monkeypatch.setattr(statement, "DRUK", str(tmp_path / "nope.otf"))
    spec = _write_spec(tmp_path, SPEC)
    out = tmp_path / "fallback.png"
    res = runner.invoke(standalone_app, ["statement", str(spec), str(out), "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)  # the warning is suppressed in --json mode
    assert "Druk-Medium.otf" in payload["font_warnings"]
    assert Path(payload["out"]).is_file()


def test_render_without_any_installed_face_still_writes_a_frame(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """No Druk, Bebas, Inter or Fira (macOS/Linux, a bare Windows): Pillow's
    default face carries the render instead of an OSError."""
    from navig_generate import statement

    for name in ("DRUK", "BEBAS", "INTER_MD", "INTER_SB", "MONO_B", "MONO_R"):
        monkeypatch.setattr(statement, name, str(tmp_path / f"{name}.ttf"))
    out = tmp_path / "fontless.png"
    statement.render(prepare_line(SPEC), out, mark=None)
    from PIL import Image

    with Image.open(out) as im:
        assert im.size == (W, H)


def test_cli_warns_and_renders_when_the_fallback_face_itself_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Inter-SemiBold missing is a parity warning, not a fatal error."""
    from navig_generate import statement

    monkeypatch.setattr(statement, "INTER_SB", str(tmp_path / "nope.ttf"))
    spec = _write_spec(tmp_path, SPEC)
    out = tmp_path / "o.png"
    res = runner.invoke(standalone_app, ["statement", str(spec), str(out), "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert "Inter-SemiBold.ttf" in payload["font_warnings"]
    assert Path(payload["out"]).is_file()


def test_cli_without_pillow_names_the_extra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A base install has no Pillow: a clean exit 1 with the install hint, not a traceback."""
    import sys

    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps(SPEC), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "PIL", None)
    with evicted_modules(monkeypatch, ("navig_generate.statement",)):
        res = runner.invoke(standalone_app, ["statement", str(spec), str(tmp_path / "o.png")])
    assert res.exit_code == 1, res.output
    assert "navig-generate[process]" in res.output
    assert not (tmp_path / "o.png").exists()


def test_cli_relative_workspace_resolves_against_the_invocation_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Mounted under navig, cwd is the active space; -C ./assets means where the
    # operator typed it (NAVIG_INVOCATION_CWD), like spec / out / --mark.
    from navig_generate import statement

    invoked, space = tmp_path / "invoked", tmp_path / "space"
    (invoked / "assets").mkdir(parents=True)
    space.mkdir()
    spec = _write_spec(invoked, SPEC)
    seen: dict = {}

    def _render(parts, out, *, mark=None):
        seen["mark"] = mark
        return out

    monkeypatch.setattr(statement, "render", _render)
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(invoked))
    monkeypatch.chdir(space)
    res = runner.invoke(standalone_app,
                        ["statement", str(spec), str(invoked / "o.png"), "-C", "./assets", "--json"])
    assert res.exit_code == 0, res.output
    assert Path(seen["mark"]) == (invoked / "assets" / "mark.png").resolve()


def test_missing_fonts_names_an_absent_bebas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Bebas carries Cyrillic headlines; its absence must be reported too."""
    from navig_generate import statement

    monkeypatch.setattr(statement, "BEBAS", str(tmp_path / "nope.ttf"))
    assert "BebasNeue Bold.ttf" in statement.missing_fonts()


def test_red_phrase_keeps_its_colour_across_a_wrapped_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A `*phrase*` split over two lines stays red on the continuation, and
    the text after its closing marker goes back to white."""
    from PIL import ImageDraw

    from navig_generate import statement

    head = f"WHEN {SPLIT}FIVE"
    tail = f"PEOPLE{SPLIT} AGREE"
    monkeypatch.setattr(statement, "wrap", lambda d, text, fnt, maxw: [head, tail] if text else [])
    drawn: list[tuple[str, tuple]] = []
    real_text = ImageDraw.ImageDraw.text

    def _text(self, xy, text, *args, **kwargs):
        if kwargs.get("fill") in (statement.KET_T, statement.WHITE):
            drawn.append((text, kwargs["fill"]))
        return real_text(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", _text)
    spec = {"line": head + " " + tail, "hud": False, "mark": False}
    statement.render(spec, tmp_path / "wrap.png", mark=None)
    assert drawn == [
        ("WHEN ", statement.WHITE),
        ("FIVE", statement.KET_T),
        ("PEOPLE", statement.KET_T),
        (" AGREE", statement.WHITE),
    ]


def _opaque_rows(png: Path) -> list[int]:
    from PIL import Image

    alpha = Image.open(png).getchannel("A")
    bbox_rows = [y for y in range(alpha.height) if alpha.crop((0, y, alpha.width, y + 1)).getbbox()]
    return bbox_rows


def test_hud_stays_inside_the_platform_safe_zone(tmp_path: Path):
    """Reels/Stories/Shorts cover the top ~240 px and everything under FLOOR with their own UI.

    The HUD alone (no headline, no grid) must draw nothing in either band, or the frame
    and readout end up under the platform's header and caption bar.
    """
    from navig_generate.statement import render

    mark = tmp_path / "mark.png"
    from PIL import Image

    Image.new("RGBA", (46, 46), (255, 255, 255, 255)).save(mark)
    out = render({"line": "", "grid": False, "coords": "48.85N", "clock": "04:12", "bip": True},
                 tmp_path / "hud.png", mark=mark)
    rows = _opaque_rows(out)
    assert rows, "the HUD drew nothing — the check would pass vacuously"
    assert min(rows) >= HUD_TOP - 2, f"HUD reaches y={min(rows)}, above the safe zone ({HUD_TOP})"
    assert max(rows) <= FLOOR + 2, f"HUD reaches y={max(rows)}, below FLOOR ({FLOOR})"


def test_bottom_brackets_clear_the_text_block(tmp_path: Path):
    """The bottom brackets close on FLOOR; the text block must end above it, never under an arm."""
    from navig_generate.statement import render

    spec = prepare_line({"line": "THE OPERATOR *SEES* EVERYTHING",
                         "sub": "two lines of subtitle so the block reaches its lowest point here",
                         "tag": "signal", "hud": False, "grid": False})
    rows = _opaque_rows(render(spec, tmp_path / "text.png"))
    assert rows, "the text block drew nothing — the check would pass vacuously"
    assert max(rows) < FLOOR - 3, f"text reaches y={max(rows)}, into the bracket line at FLOOR ({FLOOR})"
