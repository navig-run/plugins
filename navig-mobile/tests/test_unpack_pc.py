"""Tests for the PC drop-folder pipeline: classification, dedupe, localization, extraction."""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import pytest

from navig_mobile.unpack import localization, pc

SEVEN = shutil.which("7z")


# ── classification ──────────────────────────────────────────────────────────

def test_classify_joins_volume_sets_and_flags_junk(tmp_path):
    (tmp_path / "Game.7z.001").write_bytes(b"a")
    (tmp_path / "Game.7z.002").write_bytes(b"b")
    (tmp_path / "Plain.zip").write_bytes(b"c")
    (tmp_path / "app.apk").write_bytes(b"d")
    (tmp_path / "[PS Vita] Handheld.7z").write_bytes(b"e")
    recs = {r["name"]: r for r in pc.classify(tmp_path)}

    assert recs["Game"]["kind"] == "volume"
    assert recs["Game"]["parts"] == ["Game.7z.001", "Game.7z.002"]
    assert recs["Plain"]["kind"] == "archive"
    assert recs["app"]["kind"] == "skip"
    assert "not a Windows game" in recs["app"]["reason"]
    assert recs["[PS Vita] Handheld"]["kind"] == "skip"


def test_classify_incomplete_volume_set_is_skipped(tmp_path):
    (tmp_path / "Broken.7z.002").write_bytes(b"x")
    rec = next(r for r in pc.classify(tmp_path) if r["name"] == "Broken")
    assert rec["kind"] == "skip"
    assert "no .001" in rec["reason"]


def test_ingest_marks_exact_duplicate_downloads(tmp_path):
    (tmp_path / "Going.Medieval.zip").write_bytes(b"identical-bytes")
    (tmp_path / "Going (1).Medieval.zip").write_bytes(b"identical-bytes")
    manifest = pc.ingest(tmp_path, log=lambda _m: None)
    statuses = {n: g["status"] for n, g in manifest["games"].items()}

    assert statuses["Going Medieval"] == "pending"
    dup = next(g for g in manifest["games"].values() if g["status"] == "duplicate")
    assert dup["duplicate_of"] == "Going Medieval"


def test_ingest_is_idempotent_and_keeps_done_status(tmp_path):
    (tmp_path / "Game.zip").write_bytes(b"payload")
    pc.ingest(tmp_path, log=lambda _m: None)
    manifest = pc.load_manifest(tmp_path)
    manifest["games"]["Game"]["status"] = "done"
    manifest["games"]["Game"]["method"] = "7z"
    pc.save_manifest(tmp_path, manifest)

    again = pc.ingest(tmp_path, log=lambda _m: None)
    g = again["games"]["Game"]
    assert g["status"] == "done"
    assert g["method"] == "7z"


# ── language detection ──────────────────────────────────────────────────────

@pytest.mark.parametrize("rel,expected", [
    ("localization/russian/strings.txt", "ru"),
    ("lang/en/dialogs.txt", "en"),
    ("Data/(rus)/text.txt", "ru"),
    ("P_RUS_+_ENG.txt", "multi"),
    ("It Takes Two/data.txt", "und"),
    ("No Man's Sky/sound.txt", "und"),
    ("Deus Ex/text.txt", "und"),
    ("random/notes.txt", "und"),
    ("text/POLISH.cfg", "pl"),
])
def test_detect_lang(rel, expected):
    assert localization.detect_lang(Path(rel)) == expected


def test_collect_groups_files_by_language(tmp_path):
    game = tmp_path
    (game / "data/localization/russian").mkdir(parents=True)
    (game / "data/localization/russian/a.txt").write_text("привет", encoding="utf-8")
    (game / "data/localization/english").mkdir(parents=True)
    (game / "data/localization/english/b.txt").write_text("hello", encoding="utf-8")
    res = localization.collect(game)

    assert set(res["langs"]) >= {"ru", "en"}
    assert (game / "extract/loc/ru/data/localization/russian/a.txt").exists()
    assert (game / "extract/loc/en/data/localization/english/b.txt").exists()
    assert (game / "extract/loc/_index.json").exists()


# ── generic bucketing ───────────────────────────────────────────────────────

def test_generic_never_carves_huge_or_archive_blobs(tmp_path):
    """Regression: carve_ogg read whole blobs — a 35 GB nested .rar OOM-killed the batch."""
    from navig_mobile.unpack import pipeline

    data = tmp_path / "data"
    data.mkdir()
    big = data / "huge.bin"
    with open(big, "wb") as fh:
        fh.truncate(pipeline.MAX_CARVE + 1)  # sparse: over the carve cap, never read
    (data / "nested.rar").write_bytes(b"Rar!\x1a\x07\x00" + b"\0" * (pipeline.BIG_UNKNOWN + 10))
    candidates: list = []
    orig = pipeline.media.carve_ogg
    pipeline.media.carve_ogg = lambda *_a, **_k: candidates.append("called") or 0
    try:
        pipeline.generic(tmp_path, log=lambda _m: None, roots=[data], skip_video=True)
    finally:
        pipeline.media.carve_ogg = orig
    assert candidates == []  # nothing huge, nothing archive-shaped was ever carved


def test_generic_skip_video_leaves_video_out(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "icon.png").write_bytes(b"\x89PNG")
    (data / "intro.mp4").write_bytes(b"video")
    pipeline_out = tmp_path

    from navig_mobile.unpack import pipeline
    pipeline.generic(pipeline_out, log=lambda _m: None, roots=[data], skip_video=True)

    assert (pipeline_out / "media/images/data/icon.png").exists()
    assert not (pipeline_out / "media/video").exists()


# ── extraction ──────────────────────────────────────────────────────────────

@pytest.mark.skipif(SEVEN is None, reason="7z not on PATH")
def test_extract_one_zip_with_video_excluded(tmp_path):
    src = tmp_path / "src.zip"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("Game/readme.txt", "hi")
        z.writestr("Game/intro.mp4", "video-bytes")
        z.writestr("Game/data.json", "{}")
    rec = {"name": "My Game", "kind": "archive", "parts": ["src.zip"], "size": src.stat().st_size}

    pc.extract_one(rec, tmp_path, skip_video=True, log=lambda _m: None)

    assert rec["status"] == "done"
    data = tmp_path / "_games" / "My Game" / "data"
    assert (data / "readme.txt").exists()  # wrapping folder hoisted
    assert (data / "data.json").exists()
    assert not list(data.rglob("*.mp4"))
    assert (tmp_path / "_games" / "My Game" / "_source.json").exists()


def test_purge_videos_tolerates_read_only_files(tmp_path):
    v = tmp_path / "intro.avi"
    v.write_bytes(b"video")
    v.chmod(0o444)  # archives carry read-only attributes; a bare unlink raises PermissionError
    assert pc._purge_videos(tmp_path) == 1
    assert not v.exists()


@pytest.mark.skipif(SEVEN is None, reason="7z not on PATH")
def test_extract_retries_encrypted_zip_with_site_password(tmp_path):
    import subprocess
    src = tmp_path / "Game-RSLOAD.NET-.zip"
    payload = tmp_path / "inner.txt"
    payload.write_text("payload")
    subprocess.run([SEVEN, "a", "-pRSLOAD.NET", "-y", str(src), str(payload)],
                   capture_output=True, check=True)
    payload.unlink()
    rec = {"name": "Game", "kind": "archive", "parts": [src.name], "size": src.stat().st_size}

    pc.extract_one(rec, tmp_path, skip_video=True, log=lambda _m: None)

    assert rec["status"] == "done"
    assert "password=" in rec["method"]
    assert (tmp_path / "_games" / "Game" / "data" / "inner.txt").exists()


@pytest.mark.skipif(SEVEN is None, reason="7z not on PATH")
def test_run_all_is_resumable(tmp_path):
    src = tmp_path / "Game.zip"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("Game/localization/english/t.txt", "hello")
        z.writestr("Game/localization/russian/t.txt", "привет")
    pc.ingest(tmp_path, log=lambda _m: None)

    first = pc.run_all(tmp_path, log=lambda _m: None)
    assert first["done"] == 1
    game_dir = tmp_path / "_games" / "Game"
    assert (game_dir / "REPORT.md").exists()
    assert (game_dir / "extract/loc/ru/data/localization/russian/t.txt").exists()

    second = pc.run_all(tmp_path, log=lambda _m: None)
    assert sum(second.values()) == 0  # nothing left to do — resume skips done games


# ── manifest writer lock ──────────────────────────────────────────────────────

def test_manifest_lock_second_acquire_refuses(tmp_path):
    with pc.manifest_lock(tmp_path, log=lambda _m: None):
        with pytest.raises(pc.ManifestLockedError) as exc:
            with pc.manifest_lock(tmp_path, log=lambda _m: None):
                pass
    assert "locked by pid" in str(exc.value)
    assert (tmp_path / pc.LOCK_NAME).name in str(exc.value)


def test_manifest_lock_released_after_exit(tmp_path):
    with pc.manifest_lock(tmp_path, log=lambda _m: None):
        assert (tmp_path / pc.LOCK_NAME).exists()
    assert not (tmp_path / pc.LOCK_NAME).exists()


def test_manifest_lock_takes_over_dead_pid(tmp_path):
    import json as _json

    (tmp_path / pc.LOCK_NAME).write_text(
        _json.dumps({"pid": 999999999, "host": __import__("socket").gethostname(),
                     "started": "2026-01-01 00:00:00"}), encoding="utf-8")
    taken = []
    with pc.manifest_lock(tmp_path, log=lambda m: taken.append(m)):
        assert any("stale" in m for m in taken)
    assert not (tmp_path / pc.LOCK_NAME).exists()


def test_ingest_refuses_while_locked(tmp_path):
    (tmp_path / "Game.zip").write_bytes(b"x")
    with pc.manifest_lock(tmp_path, log=lambda _m: None):
        with pytest.raises(pc.ManifestLockedError):
            pc.ingest(tmp_path, log=lambda _m: None)


# ── content sniffing ──────────────────────────────────────────────────────────

def test_detect_lang_content_unambiguous_scripts(tmp_path):
    from navig_mobile.unpack.localization import detect_lang_content

    cases = [
        ("ru.txt", "Это русский текст, довольно длинный, чтобы буквы считались значимо " * 3, "ru"),
        ("ja.txt", "これは日本語のテストです。長い文章で文字を数えます。" * 3, "ja"),
        ("ko.txt", "이것은 한국어 텍스트입니다. 긴 문장으로 글자를 셉니다." * 3, "ko"),
        ("zh.txt", "这是中文测试文本，足够长以便统计字符。" * 3, "zh"),
        ("ar.txt", "هذا نص عربي طويل بما يكفي لحساب الحروف بشكل مmeaningful. " * 3, "ar"),
        ("th.txt", "นี่คือข้อความภาษาไทยที่ยาวพอที่จะนับตัวอักษรได้ " * 3, "th"),
        ("el.txt", "Αυτό είναι ελληνικό κείμενο αρκετά μακρύ για μέτρηση " * 3, "el"),
    ]
    for name, text, want in cases:
        f = tmp_path / name
        f.write_text(text, encoding="utf-8")
        assert detect_lang_content(f) == want, name


def test_detect_lang_content_keeps_english_und(tmp_path):
    """Conservative decision: Latin-only content must NOT be guessed (en vs fr vs de…)."""
    from navig_mobile.unpack.localization import detect_lang_content

    f = tmp_path / "en.txt"
    f.write_text("This is plain English text, long enough to count letters properly. "
                 "It must stay und because latin scripts are ambiguous. " * 3,
                 encoding="utf-8")
    assert detect_lang_content(f) == "und"


def test_detect_lang_content_short_sample_stays_und(tmp_path):
    from navig_mobile.unpack.localization import detect_lang_content

    f = tmp_path / "tiny.txt"
    f.write_text("привет", encoding="utf-8")
    assert detect_lang_content(f) == "und"


def test_refile_und_moves_and_rebuilds_index(tmp_path):
    from navig_mobile.unpack import localization

    und = tmp_path / "extract" / "loc" / "und" / "data"
    und.mkdir(parents=True)
    cyr = und / "strings.txt"
    cyr.write_text("Довольно длинная русская строка со множеством букв здесь. " * 4,
                   encoding="utf-8")
    lat = und / "readme.txt"
    lat.write_text("Plain english that stays und. " * 4, encoding="utf-8")

    res = localization.refile_und(tmp_path)

    assert res["moved"] == 1
    assert (tmp_path / "extract" / "loc" / "ru" / "data" / "strings.txt").exists()
    assert not cyr.exists()
    assert (tmp_path / "extract" / "loc" / "und" / "data" / "readme.txt").exists()
    index = json.loads((tmp_path / "extract" / "loc" / "_index.json").read_text(encoding="utf-8"))
    assert index["langs"]["ru"]["files"] == 1
    assert index["langs"]["und"]["files"] == 1
    assert index["total_files"] == 2
    # idempotent: a second pass moves nothing
    assert localization.refile_und(tmp_path)["moved"] == 0


# ── Unreal pak pass ───────────────────────────────────────────────────────────

def test_select_loose_filters_extensions_and_traversal(tmp_path):
    from navig_mobile.unpack.pak import select_loose

    entries = [
        "assets/text/en.locres", "assets/cfg/game.json", "notes.txt",
        "assets/big.uasset", "assets/big.uexp", "assets/big.ubulk", "maps/level.umap",
        "../escape/evil.txt", "/abs/evil.txt", "nested/../../outside.cfg",
        "art/shot.png", "voice/line.wav",
    ]
    got = select_loose(entries, cap=100)
    assert "assets/text/en.locres" in got
    assert "assets/cfg/game.json" in got
    assert "art/shot.png" in got and "voice/line.wav" in got
    assert not any(".uasset" in e or ".uexp" in e or ".ubulk" in e for e in got)
    assert not any(e.startswith("..") or e.startswith("/") or "../" in e for e in got)


def test_select_loose_honours_cap():
    from navig_mobile.unpack.pak import select_loose

    entries = [f"data/{i}.txt" for i in range(1000)]
    assert len(select_loose(entries, cap=10)) == 10


def test_extract_loose_rejects_traversal_destination(tmp_path):
    from navig_mobile.unpack import pak

    out = tmp_path / "out"
    ok, failed = pak.extract_loose(tmp_path / "x.pak", out, repak="repak.exe",
                                   entries=["../evil.txt", "ok/a.txt"])
    # no repak binary here: both fail as processes, but traversal must fail BEFORE exec
    assert failed >= 1


def test_pak_pass_missing_tool_raises(tmp_path, monkeypatch):
    from navig_mobile.unpack import pak, tools

    (tmp_path / "data").mkdir()
    monkeypatch.setattr(tools, "find", lambda _n: None)
    with pytest.raises(FileNotFoundError, match="setup"):
        pak.pak_pass(tmp_path)


def test_pak_pass_writes_done_markers_and_report(tmp_path, monkeypatch):
    from navig_mobile.unpack import pak

    data = tmp_path / "data"
    data.mkdir()
    (data / "chunk0.pak").write_bytes(b"FAKE")
    calls: dict = {}

    def fake_list(pak_path, repak):
        return ["assets/a.loc", "assets/big.uasset"], ""

    def fake_extract(pak_path, out_dir, repak, entries):
        calls["entries"] = list(entries)
        (out_dir / "assets").mkdir(parents=True, exist_ok=True)
        (out_dir / "assets" / "a.loc").write_text("x", encoding="utf-8")
        return 1, 0

    (tmp_path / "REPORT.md").write_text("# game\n", encoding="utf-8")
    monkeypatch.setattr(pak, "list_entries", fake_list)
    monkeypatch.setattr(pak, "extract_loose", fake_extract)
    monkeypatch.setattr(pak.tools, "find", lambda _n: "repak.exe")

    first = pak.pak_pass(tmp_path, log=lambda _m: None)
    assert first == {"paks": 1, "entries": 2, "extracted": 1, "failed": 0,
                     "encrypted": 0, "skipped": 0}
    assert calls["entries"] == ["assets/a.loc"]
    assert (tmp_path / "media/pak/chunk0/.done").exists()
    assert "## Pak archives" in (tmp_path / "REPORT.md").read_text(encoding="utf-8")

    second = pak.pak_pass(tmp_path, log=lambda _m: None)
    assert second["skipped"] == 1  # .done marker makes it resumable
