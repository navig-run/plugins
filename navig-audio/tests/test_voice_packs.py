"""Offline pack manager: manifest round-trip, verified/atomic install, removal safety.

The three properties this module exists for, each pinned by a regression test:

* a download that does not match its pinned SHA-256 never becomes an installed pack
  (and no partial file is left behind for a later step to trust);
* a pack directory only appears whole — a crash mid-install leaves nothing visible, and
  a pre-existing broken directory is quarantined, not blind-deleted;
* no pack name can read or write outside the packs directory.

Everything runs without network (``urlopen`` is stubbed) and without sherpa-onnx.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tarfile
import urllib.error
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_audio.commands import voice as cmd
from navig_audio.voice import packs

runner = CliRunner()


# ── fixtures / helpers ────────────────────────────────────────────────────────


@pytest.fixture
def root(tmp_path, monkeypatch):
    """An isolated packs root (never the operator's config dir)."""
    r = tmp_path / "packs"
    monkeypatch.setattr(packs, "packs_root", lambda: r)
    return r


def _build_archive(tmp: Path, name: str) -> Path:
    """A tar.bz2 shaped like the release: one top dir with model, tokens, card, espeak."""
    top = tmp / "build" / f"vits-piper-{name}"
    espeak = top / "espeak-ng-data"
    espeak.mkdir(parents=True)
    (top / f"{name}.onnx").write_bytes(b"ONNX-MODEL-BYTES" + bytes(range(64)))
    (top / "tokens.txt").write_text("a 1\nb 2\n", encoding="utf-8")
    (top / "MODEL_CARD").write_text("# model card\n", encoding="utf-8")
    (espeak / "phontab").write_text("entry\n", encoding="utf-8")
    archive = tmp / "build" / f"{name}.tar.bz2"
    with tarfile.open(archive, "w:bz2") as t:
        t.add(top, arcname=f"vits-piper-{name}")
    return archive


def _fake_download(archive: Path, *, fail: bool = False):
    """Stand in for the network: copy the fixture archive where the stream would land."""
    calls: list[str] = []

    def _install(url, dest, *, expect_sha256, expect_bytes, progress=None):
        calls.append(url)
        if fail:
            raise packs.PackError(f"download failed for {url} — simulated")
        shutil.copyfile(archive, dest)
        if progress is not None:
            progress(dest.stat().st_size, dest.stat().st_size)

    _install.calls = calls  # type: ignore[attr-defined]
    return _install


def _seed_pack(root: Path, name: str) -> Path:
    """A hand-built installed pack (manifest + files) — for remove/list tests."""
    spec = packs.get_pack(name)
    d = root / name
    (d / "espeak-ng-data").mkdir(parents=True)
    (d / f"{name}.onnx").write_bytes(b"O" * 48)
    (d / "tokens.txt").write_text("a 1\n", encoding="utf-8")
    (d / "MODEL_CARD").write_text("card", encoding="utf-8")
    (d / "espeak-ng-data" / "phontab").write_text("x", encoding="utf-8")

    def entry(p: Path) -> dict:
        return {"name": p.name, "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "bytes": p.stat().st_size}

    count, total, digest = packs._tree_summary(d / "espeak-ng-data")
    files = [
        entry(d / f"{name}.onnx"),
        entry(d / "tokens.txt"),
        entry(d / "MODEL_CARD"),
        {"name": "espeak-ng-data", "kind": "tree", "files": count, "bytes": total, "sha256": digest},
    ]
    manifest = {
        "name": spec.name, "lang": spec.lang, "voice_id": spec.voice_id, "engine": spec.engine,
        "url": spec.url, "sha256": spec.sha256, "bytes": spec.bytes,
        "license": spec.license, "license_url": spec.license_url, "source": spec.source,
        "sample_rate": spec.sample_rate, "files": files,
        "installed_at": "2026-10-18T00:00:00+00:00",
    }
    (d / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return d


class _FakeResp:
    def __init__(self, data: bytes):
        self._bio = io.BytesIO(data)
        self.headers = {"Content-Length": str(len(data))}

    def read(self, n: int = -1) -> bytes:
        return self._bio.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ── _download: the verification itself ────────────────────────────────────────


def test_download_accepts_matching_bytes_and_leaves_no_partial(tmp_path, monkeypatch):
    data = b"voice-pack-bytes"
    sha = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(
        packs.urllib.request, "urlopen", lambda req, timeout=0: _FakeResp(data)
    )
    dest = tmp_path / "pack.tar.bz2"
    packs._download("https://example.invalid/pack", dest, expect_sha256=sha, expect_bytes=len(data))
    assert dest.read_bytes() == data
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_rejects_a_checksum_mismatch_and_removes_the_partial(tmp_path, monkeypatch):
    """Regression: unverified audio must never land where install could pick it up."""
    monkeypatch.setattr(
        packs.urllib.request, "urlopen", lambda req, timeout=0: _FakeResp(b"evil-bytes")
    )
    dest = tmp_path / "pack.tar.bz2"
    with pytest.raises(packs.PackError, match="checksum mismatch"):
        packs._download(
            "https://example.invalid/pack", dest,
            expect_sha256="0" * 64, expect_bytes=len(b"evil-bytes"),
        )
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_rejects_a_size_mismatch_even_when_the_hash_would_match(tmp_path, monkeypatch):
    data = b"truncated"
    sha = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(
        packs.urllib.request, "urlopen", lambda req, timeout=0: _FakeResp(data)
    )
    dest = tmp_path / "pack.tar.bz2"
    with pytest.raises(packs.PackError, match="size mismatch"):
        packs._download("https://example.invalid/pack", dest, expect_sha256=sha, expect_bytes=999)
    assert not dest.exists()


def test_download_network_failure_leaves_nothing_behind(tmp_path, monkeypatch):
    def _boom(req, timeout=0):
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr(packs.urllib.request, "urlopen", _boom)
    dest = tmp_path / "pack.tar.bz2"
    with pytest.raises(packs.PackError, match="download failed"):
        packs._download("https://example.invalid/pack", dest, expect_sha256="a" * 64, expect_bytes=10)
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()


# ── install: atomic, idempotent, manifest round-trip ──────────────────────────


def test_manifest_round_trip_after_a_real_install(root, tmp_path, monkeypatch):
    name = "en_US-ljspeech-medium"
    archive = _build_archive(tmp_path, name)
    monkeypatch.setattr(packs, "_download", _fake_download(archive))

    dest = packs.install(name)
    assert dest == root / name
    m = packs.installed_manifest(name)
    # The task's manifest contract, field by field.
    for field in ("name", "lang", "voice_id", "engine", "url", "sha256", "bytes",
                  "license", "license_url", "installed_at", "files"):
        assert field in m, field
    assert m["name"] == name and m["lang"] == "en" and m["engine"] == "piper"
    assert m["license"] == "public domain"
    assert m["files"] and all({"name", "sha256", "bytes"} <= set(f) for f in m["files"])
    assert packs.is_installed(name)
    assert packs.verify(name) == []
    # The flatten step lifted the archive's single top dir: files sit at the pack root.
    assert (dest / f"{name}.onnx").is_file() and (dest / "tokens.txt").is_file()
    assert (dest / "espeak-ng-data" / "phontab").is_file()
    assert not list(root.glob(".en_US-ljspeech-medium.*")), "temp dir leaked"


def test_reinstall_of_an_intact_pack_downloads_nothing(root, tmp_path, monkeypatch):
    name = "ru_RU-denis-medium"
    archive = _build_archive(tmp_path, name)
    fake = _fake_download(archive)
    monkeypatch.setattr(packs, "_download", fake)

    packs.install(name)
    calls_first = len(fake.calls)
    packs.install(name)  # idempotent
    assert len(fake.calls) == calls_first, "an intact pack must not be re-downloaded"


def test_a_failed_download_leaves_no_pack_visible_and_quarantines_the_broken_one(root, tmp_path, monkeypatch):
    """A partial download never counts as installed; a broken dir is set aside, not erased."""
    name = "fr_FR-siwis-medium"
    broken = root / name
    broken.mkdir(parents=True)
    (broken / "manifest.json").write_text("{not json", encoding="utf-8")  # unreadable manifest
    (broken / "half.onnx").write_bytes(b"partial")

    failing = _fake_download(Path("unused"), fail=True)
    monkeypatch.setattr(packs, "_download", failing)

    with pytest.raises(packs.PackError, match="download failed"):
        packs.install(name)

    assert not broken.exists(), "the broken directory must not survive as if installed"
    assert not packs.is_installed(name)
    quarantined = list(root.glob(f".{name}.quarantine-*"))
    assert quarantined, "the broken directory must be quarantined, not deleted"
    assert (quarantined[0] / "half.onnx").read_bytes() == b"partial", "evidence kept"


def test_a_crash_mid_install_leaves_nothing_visible(root, tmp_path, monkeypatch):
    name = "fr_FR-siwis-medium"
    archive = _build_archive(tmp_path, name)
    monkeypatch.setattr(packs, "_download", _fake_download(archive))

    def _crash(d):  # after download+extract, before the rename
        raise packs.PackError("simulated crash")

    monkeypatch.setattr(packs, "_flatten_single_top", _crash)
    with pytest.raises(packs.PackError, match="simulated crash"):
        packs.install(name)
    assert not (root / name).exists()
    assert not packs.is_installed(name)
    assert list(root.glob(f".{name}.*")) == [], "temp dir must be cleaned up"


def test_install_requires_the_model_files(root, tmp_path, monkeypatch):
    """An archive with no model is refused before anything becomes visible."""
    name = "en_US-ljspeech-medium"
    top = tmp_path / "build" / f"vits-piper-{name}"
    top.mkdir(parents=True)
    (top / "README").write_text("no model here", encoding="utf-8")
    archive = tmp_path / "build" / f"{name}.tar.bz2"
    with tarfile.open(archive, "w:bz2") as t:
        t.add(top, arcname=f"vits-piper-{name}")
    monkeypatch.setattr(packs, "_download", _fake_download(archive))

    with pytest.raises(packs.PackError, match="no .onnx model"):
        packs.install(name)
    assert not (root / name).exists()


# ── names: traversal is refused everywhere ────────────────────────────────────


def test_no_pack_name_escapes_the_packs_directory(root):
    for bad in ("..", "../etc", "a/b", "a\\b", ".hidden", "-x", "x-", "", "a..b",
                "x" * 81, "pack\x00"):
        with pytest.raises(packs.PackError):
            packs.pack_dir(bad, root=root)
    with pytest.raises(packs.PackError, match="unknown pack"):
        packs.get_pack("../../secret")
    with pytest.raises(packs.PackError, match="unknown pack"):
        packs.remove("nope-not-a-pack", root=root)


def test_pack_dir_resolves_inside_the_root(tmp_path):
    root = tmp_path / "packs"
    root.mkdir()
    d = packs.pack_dir("en_US-ljspeech-medium", root=root)
    assert d == (root / "en_US-ljspeech-medium").resolve()
    assert d.parent == root.resolve()


# ── remove: only ever its own directory ───────────────────────────────────────


def test_remove_deletes_only_its_pack(root, tmp_path):
    a = _seed_pack(root, "ru_RU-denis-medium")
    b = _seed_pack(root, "en_US-ljspeech-medium")
    shared = root / "_shared" / "leftover"
    shared.mkdir(parents=True)
    (shared / "keep.txt").write_text("keep", encoding="utf-8")

    packs.remove("ru_RU-denis-medium", root=root)

    assert not a.exists()
    assert b.exists() and packs.is_installed("en_US-ljspeech-medium")
    assert (shared / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_remove_of_an_absent_pack_is_an_error_not_a_noop(root):
    with pytest.raises(packs.PackError, match="not installed"):
        packs.remove("en_US-ljspeech-medium", root=root)


def test_verify_names_a_corrupted_file(root):
    d = _seed_pack(root, "en_US-ljspeech-medium")
    (d / "tokens.txt").write_text("tampered", encoding="utf-8")
    problems = packs.verify("en_US-ljspeech-medium", root=root)
    assert problems and any("tokens.txt" in p for p in problems)


def test_verify_on_a_missing_pack_points_at_install(root):
    problems = packs.verify("ru_RU-denis-medium", root=root)
    assert len(problems) == 1 and "not installed" in problems[0]


# ── CLI: list / install / remove ──────────────────────────────────────────────


def test_list_shows_every_pack_with_license_and_json(root, monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")
    res = runner.invoke(cmd.voice_app, ["packs", "list"])
    assert res.exit_code == 0, res.output
    for name in (p.name for p in packs.registry()):
        assert name in res.output
    assert "CC-BY 4.0" in res.output and "CC0" in res.output and "public domain" in res.output
    assert "○" in res.output  # nothing installed → the available glyph, never a fake ●
    assert "navig voice packs install" in res.output  # the next-step nudge

    res = runner.invoke(cmd.voice_app, ["packs", "list", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert [p["name"] for p in data["packs"]] == [p.name for p in packs.registry()]
    assert all(p["installed"] is False for p in data["packs"])
    assert data["engine"]["ready"] is False
    assert "_rich" not in json.dumps(data)  # presentation keys never reach a script


def test_list_marks_installed_packs(root, monkeypatch):
    _seed_pack(root, "fr_FR-siwis-medium")
    monkeypatch.setenv("COLUMNS", "120")
    res = runner.invoke(cmd.voice_app, ["packs", "list"])
    assert res.exit_code == 0, res.output
    assert "●" in res.output and "installed" in res.output
    data = json.loads(runner.invoke(cmd.voice_app, ["packs", "list", "--json"]).output)
    assert [p["name"] for p in data["packs"] if p["installed"]] == ["fr_FR-siwis-medium"]


def test_install_prints_the_facts_before_downloading_and_can_be_declined(root, monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")
    calls: list[str] = []
    monkeypatch.setattr(packs, "install", lambda name, **kw: calls.append(name) or root / name)

    res = runner.invoke(cmd.voice_app, ["packs", "install", "en_US-ljspeech-medium"], input="n\n")
    assert res.exit_code != 0
    assert calls == [], "a declined install must not download"
    # everything the confirmation shows: size, license, source URL, hardware note
    assert "67.2 MB" in res.output
    assert "public domain" in res.output
    assert "github.com" in res.output
    assert "CPU-only" in res.output

    res = runner.invoke(cmd.voice_app, ["packs", "install", "en_US-ljspeech-medium", "--yes"])
    assert res.exit_code == 0, res.output
    assert calls == ["en_US-ljspeech-medium"]


def test_install_of_an_unknown_pack_exits_2(root):
    res = runner.invoke(cmd.voice_app, ["packs", "install", "xx_Nope-medium", "--yes"])
    assert res.exit_code == 2 and "unknown pack" in res.output


def test_remove_requires_confirmation_and_only_then_deletes(root, monkeypatch):
    _seed_pack(root, "ru_RU-denis-medium")
    res = runner.invoke(cmd.voice_app, ["packs", "remove", "ru_RU-denis-medium"], input="n\n")
    assert res.exit_code != 0
    assert (root / "ru_RU-denis-medium").exists(), "declined remove must delete nothing"

    res = runner.invoke(cmd.voice_app, ["packs", "remove", "ru_RU-denis-medium", "--yes"])
    assert res.exit_code == 0, res.output
    assert not (root / "ru_RU-denis-medium").exists()


def test_remove_of_an_uninstalled_pack_exits_1(root):
    res = runner.invoke(cmd.voice_app, ["packs", "remove", "en_US-ljspeech-medium", "--yes"])
    assert res.exit_code == 1 and "not installed" in res.output
