"""Smoke + behaviour tests for the standalone `navig-dedupe` / `navig dedupe` CLI.

Drives the same `dedupe_app` that navig mounts. Uses only the file (SHA-256) mode so
the tests need no external binaries (fpcalc/ffmpeg).
"""
from __future__ import annotations

import json
import shutil

import numpy as np
from PIL import Image
from typer.testing import CliRunner

from navig_dedupe.commands.dedupe import _MANIFEST, dedupe_app

runner = CliRunner()


def _two_dupes(tmp_path):
    (tmp_path / "x.bin").write_bytes(b"same-bytes")
    (tmp_path / "y.bin").write_bytes(b"same-bytes")
    (tmp_path / "u.bin").write_bytes(b"unique")


def _img(path):
    arr = np.tile(np.linspace(0, 255, 64).astype("uint8"), (64, 1))
    Image.fromarray(arr, "L").save(path)


def test_help_runs():
    r = runner.invoke(dedupe_app, ["--help"])
    assert r.exit_code == 0
    assert "scan" in r.stdout


def test_scan_dry_run_reports_without_touching(tmp_path):
    _two_dupes(tmp_path)
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files"])
    assert r.exit_code == 0
    assert "reclaimable" in r.stdout.lower()
    # dry run — nothing moved
    assert (tmp_path / "x.bin").exists()
    assert (tmp_path / "y.bin").exists()


def test_scan_move_quarantines_one_keeps_one(tmp_path):
    _two_dupes(tmp_path)
    qdir = tmp_path / "_dupes"
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "--move", str(qdir)])
    assert r.exit_code == 0
    assert "Quarantined" in r.stdout
    # exactly one of the identical pair remains in place; the other was MOVED (not deleted)
    remaining = sorted(p.name for p in tmp_path.iterdir() if p.is_file())
    assert remaining == ["u.bin", "x.bin"] or remaining == ["u.bin", "y.bin"]
    assert qdir.exists() and any(qdir.iterdir())


def test_scan_json_is_parseable(tmp_path):
    _two_dupes(tmp_path)
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "--json"])
    assert r.exit_code == 0
    data = json.loads(r.stdout)
    assert data["duplicates"] >= 1
    assert data["groups"] >= 1
    assert data["moved"] == 0


def test_skipped_mode_warnings_keep_json_stdout_parseable(tmp_path, monkeypatch):
    """`--audio --json` without fpcalc (or `--video` without ffmpeg) must still emit pure JSON."""
    from navig_dedupe import audio as ad
    from navig_dedupe.commands import dedupe as dd

    _two_dupes(tmp_path)
    monkeypatch.setattr(ad, "fpcalc_available", lambda: False)
    monkeypatch.setattr(dd.shutil, "which", lambda _name: None)
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--audio", "--video", "--json"])
    assert r.exit_code == 0, r.output
    data = json.loads(r.stdout)
    assert data["groups"] == 0
    assert "audio dedupe skipped" in r.stderr
    assert "video dedupe skipped" in r.stderr


def test_scan_no_dupes_is_clean(tmp_path):
    (tmp_path / "only.bin").write_bytes(b"alone")
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files"])
    assert r.exit_code == 0
    assert "No duplicates" in r.stdout


# ── cross-mode overlap: a byte-identical image must count ONCE, not once per mode ──

def test_cross_mode_overlap_counts_once(tmp_path):
    _img(tmp_path / "a.png")
    shutil.copy(tmp_path / "a.png", tmp_path / "b.png")  # byte-identical image
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--images", "--files", "--json"])
    assert r.exit_code == 0
    data = json.loads(r.stdout)
    # Without overlap resolution this would be 2 (file SHA + image dHash). Must be 1.
    assert data["duplicates"] == 1, data
    assert data["groups"] == 1


# ── restore: full round-trip, collision safety, manifest ──────────────────────

def test_manifest_written_on_move(tmp_path):
    _two_dupes(tmp_path)
    qdir = tmp_path / "_q"
    runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "--move", str(qdir)])
    m = qdir / _MANIFEST
    assert m.exists()
    data = json.loads(m.read_text("utf-8"))
    assert data["version"] == 1
    assert len(data["moved"]) == 1
    assert {"from", "to"} <= set(data["moved"][0])


def test_restore_round_trip(tmp_path):
    _two_dupes(tmp_path)
    qdir = tmp_path / "_q"
    runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "--move", str(qdir)])
    rr = runner.invoke(dedupe_app, ["restore", str(qdir)])
    assert rr.exit_code == 0, rr.stdout
    assert "Restored 1" in rr.stdout
    # both originals back, and the manifest is cleared (nothing left to restore)
    assert (tmp_path / "x.bin").exists() and (tmp_path / "y.bin").exists()
    assert not (qdir / _MANIFEST).exists()


def test_restore_collision_left_in_quarantine(tmp_path):
    _two_dupes(tmp_path)
    qdir = tmp_path / "_q"
    runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "--move", str(qdir)])
    moved_from = json.loads((qdir / _MANIFEST).read_text("utf-8"))["moved"][0]["from"]
    (tmp_path / moved_from).write_bytes(b"same-bytes")  # re-occupy the original path
    rr = runner.invoke(dedupe_app, ["restore", str(qdir)])
    assert rr.exit_code == 0
    assert "left in quarantine" in rr.stdout
    assert (qdir / _MANIFEST).exists()  # manifest kept for the un-restored entry


def test_restore_without_manifest_errors(tmp_path):
    empty = tmp_path / "not_a_quarantine"
    empty.mkdir()
    rr = runner.invoke(dedupe_app, ["restore", str(empty)])
    assert rr.exit_code == 1
    assert "No restore manifest" in rr.stdout


# ── quarantine dir inside the scanned root must not be re-quarantined ──────────

def test_quarantine_inside_root_not_requarantined(tmp_path):
    _two_dupes(tmp_path)
    qdir = tmp_path / "_dupes"  # INSIDE the scanned root
    r1 = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "-r", "--move", str(qdir), "--json"])
    assert json.loads(r1.stdout)["moved"] == 1
    # repeat the SAME move op recursively — the already-quarantined file (and manifest)
    # must not be moved again, and the live original must stay put
    r2 = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "-r", "--move", str(qdir), "--json"])
    assert json.loads(r2.stdout)["moved"] == 0
    assert (tmp_path / "x.bin").exists()  # the survivor was never pushed into quarantine


# ── --verbose lists filenames; --fail-on-dupes gates CI ───────────────────────

def test_verbose_lists_duplicate_filenames(tmp_path):
    _two_dupes(tmp_path)
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "-v"])
    assert r.exit_code == 0
    # the compact view only shows counts; -v names the kept file AND the duplicate
    assert "keep" in r.stdout
    assert "x.bin" in r.stdout and "y.bin" in r.stdout


def test_filenames_with_rich_markup_print_literally(tmp_path):
    """A name shaped like Rich markup (`[red]a.bin`) must be shown as typed, not styled away.

    No `/` in the names: Windows forbids it, so closing tags cannot be portable fixtures.
    """
    (tmp_path / "[red]a.bin").write_bytes(b"same-bytes")
    (tmp_path / "[bold]b.bin").write_bytes(b"same-bytes")
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "-v"])
    assert r.exit_code == 0, r.output
    assert "[red]a.bin" in r.stdout
    assert "[bold]b.bin" in r.stdout
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files"])
    assert r.exit_code == 0, r.output
    assert "[bold]b.bin" in r.stdout  # the sorted keeper, in the table's Keep column


def test_fail_on_dupes_exits_nonzero(tmp_path):
    _two_dupes(tmp_path)
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "--fail-on-dupes"])
    assert r.exit_code == 1


def test_fail_on_dupes_clean_is_zero(tmp_path):
    (tmp_path / "only.bin").write_bytes(b"solo")
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "--fail-on-dupes"])
    assert r.exit_code == 0


def test_fail_on_dupes_still_emits_json(tmp_path):
    _two_dupes(tmp_path)
    r = runner.invoke(dedupe_app, ["scan", str(tmp_path), "--files", "--fail-on-dupes", "--json"])
    assert r.exit_code == 1
    assert json.loads(r.stdout)["duplicates"] >= 1  # JSON printed despite non-zero exit


def test_quarantine_never_overwrites_an_earlier_quarantined_file(tmp_path):
    """qdir already holds both `x.bin` and `x._dup.bin`: a third name is used."""
    from navig_dedupe.commands.dedupe import _quarantine

    root = tmp_path / "root"
    root.mkdir()
    (root / "x.bin").write_bytes(b"new")
    qdir = tmp_path / "_q"
    qdir.mkdir()
    (qdir / "x.bin").write_bytes(b"first")
    (qdir / "x._dup.bin").write_bytes(b"second")

    moved, _ = _quarantine(root, [{"mode": "file", "keep": None, "drop": ["x.bin"]}], qdir)
    assert moved == 1
    assert (qdir / "x.bin").read_bytes() == b"first"
    assert (qdir / "x._dup.bin").read_bytes() == b"second"
    assert (qdir / "x._dup2.bin").read_bytes() == b"new"
    entry = json.loads((qdir / _MANIFEST).read_text("utf-8"))["moved"][-1]
    assert entry["to"] == "x._dup2.bin"


def test_an_unreadable_prior_manifest_is_set_aside_not_overwritten(tmp_path):
    """Malformed earlier restore records survive byte-for-byte beside the new manifest."""
    from navig_dedupe.commands.dedupe import _quarantine

    root = tmp_path / "root"
    root.mkdir()
    (root / "x.bin").write_bytes(b"new")
    qdir = tmp_path / "_q"
    qdir.mkdir()
    broken = b'{"version": 1, "moved": [{"from": "old.bin", "to": "old.bin"'
    (qdir / _MANIFEST).write_bytes(broken)

    moved, _ = _quarantine(root, [{"mode": "file", "keep": None, "drop": ["x.bin"]}], qdir)
    assert moved == 1
    backups = list(qdir.glob(_MANIFEST + ".corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == broken
    fresh = json.loads((qdir / _MANIFEST).read_text("utf-8"))
    assert [e["from"] for e in fresh["moved"]] == ["x.bin"]


def test_one_quarantine_reused_for_two_roots_restores_each_to_its_own(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for root, name in ((a, "a"), (b, "b")):
        root.mkdir()
        (root / f"{name}1.bin").write_bytes(name.encode() * 4)
        (root / f"{name}2.bin").write_bytes(name.encode() * 4)
    qdir = tmp_path / "_q"
    for root in (a, b):
        r = runner.invoke(dedupe_app, ["scan", str(root), "--files", "--move", str(qdir)])
        assert r.exit_code == 0, r.stdout

    rr = runner.invoke(dedupe_app, ["restore", str(qdir)])
    assert rr.exit_code == 0, rr.stdout
    assert sorted(p.name for p in a.iterdir()) == ["a1.bin", "a2.bin"]
    assert sorted(p.name for p in b.iterdir()) == ["b1.bin", "b2.bin"]


def test_a_legacy_manifest_without_entry_roots_still_restores(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    qdir = tmp_path / "_q"
    qdir.mkdir()
    (qdir / "x.bin").write_bytes(b"x")
    (qdir / _MANIFEST).write_text(json.dumps(
        {"version": 1, "root": str(root), "moved": [{"from": "x.bin", "to": "x.bin"}]}),
        "utf-8")
    rr = runner.invoke(dedupe_app, ["restore", str(qdir)])
    assert rr.exit_code == 0, rr.stdout
    assert (root / "x.bin").read_bytes() == b"x"


def test_overlapping_clusters_merge_instead_of_dropping_the_later_relation(tmp_path):
    """
    B and C are byte-identical; A is a perceptual duplicate of both. The file
    cluster claims B/C first -- the audio cluster must still pull A into the
    same group, so only one of the three survives.
    """
    from navig_dedupe.commands.dedupe import _finalize

    for name, size in (("a.mp3", 300), ("b.mp3", 100), ("c.mp3", 100)):
        (tmp_path / name).write_bytes(b"x" * size)
    clusters = [
        {"mode": "file", "keep": "b.mp3", "drop": ["c.mp3"]},
        {"mode": "audio", "keep": "a.mp3", "drop": ["b.mp3", "c.mp3"]},
    ]
    out = _finalize(tmp_path, clusters, None)
    assert len(out) == 1
    group = {out[0]["keep"], *out[0]["drop"]}
    assert group == {"a.mp3", "b.mp3", "c.mp3"}
    assert len(out[0]["drop"]) == 2


def test_finalize_still_promotes_a_survivor_when_the_keeper_is_quarantined(tmp_path):
    from navig_dedupe.commands.dedupe import _finalize

    (tmp_path / "_q").mkdir()
    for name, size in (("_q/k.bin", 10), ("x.bin", 5), ("y.bin", 9)):
        (tmp_path / name).write_bytes(b"x" * size)
    out = _finalize(tmp_path, [{"mode": "file", "keep": "_q/k.bin",
                                "drop": ["x.bin", "y.bin"]}], "_q")
    assert out[0]["keep"] == "y.bin" and out[0]["drop"] == ["x.bin"]
