"""Unreal asset conversion (ueassets) + the repak list truncation regression."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest


def _riff(payload: bytes = b"\x01" * 64) -> bytes:
    body = b"WAVE" + b"fmt " + payload
    return b"RIFF" + len(body).to_bytes(4, "little") + body


# ── regression: `repak list` output was cut to its last 2000 chars ─────────────

def test_list_entries_keeps_every_path(monkeypatch):
    from navig_mobile.unpack import pak

    paths = [f"Game/Content/Dir{i // 100}/Asset_{i:05d}.uasset" for i in range(5000)]

    def fake_run(cmd, capture_output, timeout):
        return subprocess.CompletedProcess(cmd, 0, ("\n".join(paths)).encode(), b"")

    monkeypatch.setattr(pak.subprocess, "run", fake_run)
    entries, err = pak.list_entries(Path("x.pak"), "repak.exe")
    assert err == ""
    assert len(entries) == 5000
    assert entries[0] == paths[0]


def test_run_tail_still_trims_error_text(monkeypatch):
    from navig_mobile.unpack import pak

    monkeypatch.setattr(pak.subprocess, "run", lambda cmd, capture_output, timeout:
                        subprocess.CompletedProcess(cmd, 1, b"x" * 5000, b""))
    rc, out = pak._run(["tool"])
    assert rc == 1 and len(out) == 2000


def test_pak_pass_force_ignores_done(tmp_path, monkeypatch):
    from navig_mobile.unpack import pak

    data = tmp_path / "data"
    data.mkdir()
    (data / "c.pak").write_bytes(b"P")
    (tmp_path / "media/pak/c").mkdir(parents=True)
    (tmp_path / "media/pak/c/.done").write_text("old")
    calls = []
    monkeypatch.setattr(pak.tools, "find", lambda _n: "repak.exe")
    monkeypatch.setattr(pak, "list_entries", lambda p, r: (calls.append(p) or ["a.json"], ""))
    monkeypatch.setattr(pak, "extract_loose", lambda p, o, r, e: (len(e), 0))
    assert pak.pak_pass(tmp_path, log=lambda _m: None)["skipped"] == 1 and not calls
    assert pak.pak_pass(tmp_path, log=lambda _m: None, force=True)["extracted"] == 1


# ── pure helpers ─────────────────────────────────────────────────────────────

def test_game_tag_maps_pak_versions():
    from navig_mobile.unpack.ueassets import game_tag

    assert game_tag("V11") == "ue4.26"
    assert game_tag("V5") == "ue4.20"
    assert game_tag(None) == "ue4.26"


def test_content_tops_keeps_game_art_only():
    from navig_mobile.unpack.ueassets import content_tops

    entries = [
        "Proj/Content/Environment/Room/T_Bed.uasset",
        "Proj/Content/Environment/Room/T_Bed.uexp",
        "Proj/Content/Maps/Level1.umap",                    # maps-only → skipped
        "Proj/Content/MapsOnly/L.umap",                     # maps-only → skipped
        "Proj/Content/WwiseBanks/Media/1.uasset",           # Wwise has its own pass
        "Engine/Content/EngineMaterials/M.uasset",          # engine boilerplate
        "Proj/Plugins/Foo/Content/X.uasset",                # plugin content
        "Proj/Content/../evil/T.uasset",                    # traversal
        "Proj/Config/DefaultGame.ini",
    ]
    assert content_tops(entries) == ["Environment"]


def test_wwise_media_dirs():
    from navig_mobile.unpack.ueassets import wwise_media_dirs

    entries = ["P/Content/WwiseBanks/Localized/English(US)/Media/1.ubulk",
               "P/Content/WwiseBanks/Localized/English(US)/Media/2.uexp",
               "P/Content/WwiseBanks/Media/9.uasset",
               "P/Content/WwiseBanks/Localized/English(US)/Events/E.uasset"]
    assert wwise_media_dirs(entries) == ["P/Content/WwiseBanks/Localized/English(US)/Media",
                                         "P/Content/WwiseBanks/Media"]


def test_carve_wem():
    from navig_mobile.unpack.ueassets import carve_wem

    riff = _riff()
    assert carve_wem(b"\x00" * 40 + riff + b"\xff" * 10) == riff
    assert carve_wem(b"no stream here") is None
    assert carve_wem(riff[:30]) is None          # truncated header
    assert carve_wem(riff[:-5]) is None          # declared size past the end


def test_stage_wem_prefers_ubulk_and_keeps_language(tmp_path):
    from navig_mobile.unpack.ueassets import stage_wem

    media = tmp_path / "u/P/Content/WwiseBanks/Localized/Russian(RU)/Media"
    media.mkdir(parents=True)
    (media / "1.uasset").write_bytes(b"hdr")
    (media / "1.ubulk").write_bytes(b"pad" + _riff(b"\x02" * 64))
    (media / "1.uexp").write_bytes(_riff(b"\x03" * 64))
    (media / "2.uasset").write_bytes(b"hdr")
    (media / "2.uexp").write_bytes(b"x" + _riff(b"\x04" * 64))  # small media live in uexp
    (media / "3.uasset").write_bytes(b"hdr")                    # no payload → skipped
    out = tmp_path / "wem"
    assert stage_wem(tmp_path / "u", out) == 2
    one = out / "Localized/Russian(RU)/Media/1.wem"
    assert one.read_bytes() == _riff(b"\x02" * 64)
    assert (out / "Localized/Russian(RU)/Media/2.wem").exists()


# ── the pass ─────────────────────────────────────────────────────────────────

def _fake_game(tmp_path: Path) -> Path:
    game = tmp_path / "Game"
    paks = game / "data/Proj/Content/Paks"
    paks.mkdir(parents=True)
    (paks / "pakchunk0.pak").write_bytes(b"P")
    (paks / "locked.pak").write_bytes(b"P")
    (game / "REPORT.md").write_text("# Game\n\n## Pak archives\n\nrows\n", encoding="utf-8")
    return game


def test_ue_pass_without_paks_needs_no_tools(tmp_path, monkeypatch):
    from navig_mobile.unpack import ueassets

    (tmp_path / "data").mkdir()
    monkeypatch.setattr(ueassets.tools, "find", lambda _n: None)
    assert ueassets.ue_pass(tmp_path, log=lambda _m: None)["pak_dirs"] == 0


def test_ue_pass_is_resumable_and_reports(tmp_path, monkeypatch):
    from navig_mobile.unpack import ueassets

    game = _fake_game(tmp_path)
    monkeypatch.setattr(ueassets.tools, "find", lambda n: f"{n}.exe")
    monkeypatch.setattr(ueassets, "pak_info", lambda p, r: (
        {"version": "V11", "mount": "", "encrypted": p.name == "locked.pak", "error": ""}))
    monkeypatch.setattr(ueassets, "list_all", lambda p, r: [
        "Proj/Content/Env/T_A.uasset", "Proj/Content/Env/T_A.uexp",
        "Proj/Content/UI/I.uasset", "Proj/Content/UI/I.uexp",
        "Proj/Content/WwiseBanks/Media/7.uasset"])
    calls: list[str] = []
    rcs = {"Env": 0, "UI": 1}

    def fake_umodel(umodel, paks_dir, tag, top, out, log_file):
        calls.append(top)
        assert tag == "ue4.26" and umodel == "umodel.exe"
        (out / "Game" / top).mkdir(parents=True, exist_ok=True)
        (out / "Game" / top / f"{top}.png").write_bytes(b"png")
        return rcs[top]

    def fake_run(cmd, timeout=600, tail=2000):
        if cmd[1] == "unpack":
            stage = Path(cmd[cmd.index("-o") + 1]) / "Proj/Content/WwiseBanks/Media"
            stage.mkdir(parents=True, exist_ok=True)
            (stage / "7.uasset").write_bytes(b"h")
            (stage / "7.ubulk").write_bytes(_riff())
        return 0, ""

    def fake_convert(src, dst, pattern):
        dst.mkdir(parents=True, exist_ok=True)
        for w in src.rglob(pattern):  # the real converter keeps the folder layout
            ogg = (dst / w.relative_to(src)).with_suffix(".ogg")
            ogg.parent.mkdir(parents=True, exist_ok=True)
            ogg.write_bytes(b"ogg")
        return {"inputs": 1, "ogg": 1}

    monkeypatch.setattr(ueassets, "_umodel_folder", fake_umodel)
    monkeypatch.setattr(ueassets, "_run", fake_run)
    monkeypatch.setattr(ueassets.media, "convert_audio", fake_convert)

    first = ueassets.ue_pass(game, log=lambda _m: None)
    assert calls == ["Env", "UI"]
    assert first["png"] == 2 and first["ogg"] == 1 and first["wem"] == 1
    assert first["encrypted"] == 1 and first["failed"] == 1
    assert not (game / "media/ue/_stage").exists() and not (game / "media/ue/_wem").exists()
    state = json.loads((game / "media/ue/_state.json").read_text(encoding="utf-8"))
    assert state["Proj/Content/Paks"]["folders"] == {"Env": 0, "UI": 1}

    report = (game / "REPORT.md").read_text(encoding="utf-8")
    assert "## Pak archives" in report and report.count("## Unreal assets") == 1
    assert "umodel failed on UI" in report and "locked.pak: encrypted" in report

    calls.clear()
    ueassets.ue_pass(game, log=lambda _m: None)     # resume: only the failed folder again
    assert calls == ["UI"]
    assert (game / "REPORT.md").read_text(encoding="utf-8").count("## Unreal assets") == 1

    calls.clear()
    ueassets.ue_pass(game, log=lambda _m: None, force=True)
    assert calls == ["Env", "UI"]


def test_ue_pass_missing_umodel_raises(tmp_path, monkeypatch):
    from navig_mobile.unpack import ueassets

    game = _fake_game(tmp_path)
    monkeypatch.setattr(ueassets.tools, "find", lambda n: "repak.exe" if n == "repak" else None)
    with pytest.raises(FileNotFoundError, match="umodel"):
        ueassets.ue_pass(game, log=lambda _m: None)


@pytest.mark.parametrize("unpack_rc, converts", [(124, True), (0, False)])
def test_an_incomplete_wwise_pass_is_retried(tmp_path, monkeypatch, unpack_rc, converts):
    from navig_mobile.unpack import ueassets

    game = _fake_game(tmp_path)
    monkeypatch.setattr(ueassets.tools, "find", lambda n: f"{n}.exe")
    monkeypatch.setattr(ueassets, "pak_info", lambda p, r: (
        {"version": "V11", "mount": "", "encrypted": p.name == "locked.pak", "error": ""}))
    monkeypatch.setattr(ueassets, "list_all",
                        lambda p, r: ["Proj/Content/WwiseBanks/Media/7.uasset"])

    def fake_run(cmd, timeout=600, tail=2000):
        stage = Path(cmd[cmd.index("-o") + 1]) / "Proj/Content/WwiseBanks/Media"
        stage.mkdir(parents=True, exist_ok=True)
        (stage / "7.uasset").write_bytes(b"h")
        (stage / "7.ubulk").write_bytes(_riff())
        return unpack_rc, ""

    def fake_convert(src, dst, pattern):
        if converts:
            (dst / "Media").mkdir(parents=True, exist_ok=True)
            (dst / "Media" / "7.ogg").write_bytes(b"ogg")
        return {"inputs": 1, "ogg": int(converts)}

    monkeypatch.setattr(ueassets, "_run", fake_run)
    monkeypatch.setattr(ueassets.media, "convert_audio", fake_convert)
    result = ueassets.ue_pass(game, log=lambda _m: None, textures=False)
    assert result["failed"] == 1
    state = json.loads((game / "media/ue/_state.json").read_text(encoding="utf-8"))
    assert state["Proj/Content/Paks"]["audio"] is None
    if not converts:
        assert (game / "media/ue/_wem/Media/7.wem").exists()  # the input is kept
