"""The face pass — one scan per content, and a scan is remembered once done."""
from __future__ import annotations

import numpy as np
import pytest

from navig_explore.vision import catalog, faces as FA, pipeline

cv2 = pytest.importorskip("cv2")


class _FakeEngine:
    """Finds `n` faces in any image; counts how many images it was asked about."""

    name = "fake"

    def __init__(self, n):
        self.n = n
        self.calls = 0

    def detect(self, bgr):
        self.calls += 1
        return 0, [[1, 1, 5, 5, 0.9] for _ in range(self.n)], bgr

    def embed(self, work, raw):  # noqa: ARG002
        return np.ones(4, dtype="float32") / 2


def _lib(tmp_path, paths, sha="a" * 64):
    root = (tmp_path / "lib").resolve()
    (root / ".mediaexplorer").mkdir(parents=True)
    conn = catalog.connect(root)
    img = np.full((300, 300, 3), 128, dtype=np.uint8)
    for rel in paths:
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(f), img)
        conn.execute(
            """INSERT INTO files (path, root, rel, name, ext, size, mtime, sha256,
                                  present, first_seen)
               VALUES (?,?,?,?,'.png',1,0,?,1,'')""",
            (catalog._norm(f), str(root), rel, f.name, sha))
    conn.execute("INSERT INTO assets (sha256, decoded, w, h) VALUES (?,1,300,300)", (sha,))
    conn.execute("INSERT INTO classes (sha256, class, score) VALUES (?,'photo',1.0)", (sha,))
    conn.commit()
    return root, conn


def test_identical_content_at_two_paths_is_scanned_once(tmp_path, monkeypatch):
    """Regression: one work item per path inserted the same faces twice."""
    eng = _FakeEngine(1)
    monkeypatch.setattr(FA, "get_engine", lambda _name: eng)
    root, conn = _lib(tmp_path, ["a/one.png", "b/copy.png"])
    stats = pipeline.run_faces(root, workers=2, quiet=True)
    assert stats["images"] == 1
    assert conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0] == 1


def test_a_face_free_photo_is_not_rescanned(tmp_path, monkeypatch):
    """Regression: only a detected face marked a scan done, so empty ones repeated."""
    eng = _FakeEngine(0)
    monkeypatch.setattr(FA, "get_engine", lambda _name: eng)
    root, conn = _lib(tmp_path, ["a/empty.png"])
    assert pipeline.run_faces(root, workers=1, quiet=True)["images"] == 1
    assert pipeline.run_faces(root, workers=1, quiet=True)["images"] == 0
    assert eng.calls == 1
    row = conn.execute("SELECT engine, n_faces FROM face_scans").fetchone()
    assert (row["engine"], row["n_faces"]) == ("fake", 0)


def test_an_unreadable_file_is_retried_not_marked_done(tmp_path, monkeypatch):
    eng = _FakeEngine(0)
    monkeypatch.setattr(FA, "get_engine", lambda _name: eng)
    root, conn = _lib(tmp_path, ["a/gone.png"])
    (root / "a" / "gone.png").write_bytes(b"not an image")
    pipeline.run_faces(root, workers=1, quiet=True)
    assert conn.execute("SELECT COUNT(*) FROM face_scans").fetchone()[0] == 0
