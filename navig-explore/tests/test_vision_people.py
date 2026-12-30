"""Face grouping — recall, and the merge cascade that recall exposed.

Two failures pull in opposite directions here, and both were real:

* a threshold too strict left **two thirds of all faces in no group at all**;
* loosening it exposed a latent bug where one group absorbed 12,840 photos
  while the next largest held 497.

A false merge is the worse error because it is invisible — the folder still
looks like a person, just fuller — so several of these tests exist purely to
keep that failure loud.
"""
from __future__ import annotations

import numpy as np
import pytest

from navig_explore.vision import catalog, people


def _lib(tmp_path):
    root = tmp_path / "lib"
    (root / ".mediaexplorer").mkdir(parents=True)
    return root, catalog.connect(root)


def _face(conn, face_id, sha, vec, person_id=None):
    conn.execute(
        """INSERT INTO faces (face_id, sha256, x, y, w, h, score, rotation,
                              engine, dim, vec, person_id)
           VALUES (?,?,0,0,0.2,0.2,0.9,0,'t',?,?,?)""",
        (face_id, sha, len(vec), catalog.pack_vec(vec), person_id))


def _unit(*v):
    a = np.array(v, dtype="float32")
    return a / np.linalg.norm(a)


# ── the calibrated threshold ────────────────────────────────────────────────
def test_threshold_is_a_similarity_not_a_distance():
    """Regression: this was a cosine DISTANCE of 0.38 — i.e. similarity 0.62.

    Measured on 64,446 within-person pairs from the real library, 0.62 captured
    only 30.3% of genuine same-person pairs, which is why two thirds of faces
    never grouped and nothing ever re-attached to a named person.
    """
    assert 0.30 <= people.ASSIGN_MIN_SIMILARITY <= 0.55, (
        "outside the calibrated band: cross-person pairs reach 0.325 at p99, "
        "within-person sit at 0.553 median")


# ── adoption ────────────────────────────────────────────────────────────────
def test_adopt_takes_a_clear_match_and_refuses_a_stranger(tmp_path):
    root, conn = _lib(tmp_path)
    near, far = _unit(1, 0.9, 0, 0), _unit(0, 0, 1, 0)
    conn.execute(
        "INSERT INTO people (person_id, name, locked, dim, centroid) VALUES (1,NULL,0,4,?)",
        (catalog.pack_vec(_unit(1, 1, 0, 0)),))
    _face(conn, 1, "a" * 64, near)     # clearly the same person
    _face(conn, 2, "b" * 64, far)      # clearly not
    conn.commit()

    assert people.adopt_unclustered(conn, quiet=True) == 1
    got = dict(conn.execute("SELECT face_id, person_id FROM faces").fetchall())
    assert got[1] == 1
    assert got[2] is None, "a stranger was adopted"


def test_adopt_refuses_a_face_that_sits_between_two_people(tmp_path):
    """Clearing the bar is not enough — the match must be unambiguous.

    Adopting on "nearest centroid above threshold" alone took coverage from 33%
    to 95% and visibly wrecked the largest groups: one held a woman, two men, a
    monkey mask and a cartoon emoji. A face equidistant from two people is not
    evidence about either, so it stays unassigned — which is at least visible.
    """
    root, conn = _lib(tmp_path)
    a, b = _unit(1, 0, 0, 0), _unit(0, 1, 0, 0)
    conn.execute(
        "INSERT INTO people (person_id, name, locked, dim, centroid) VALUES (1,NULL,0,4,?)",
        (catalog.pack_vec(a),))
    conn.execute(
        "INSERT INTO people (person_id, name, locked, dim, centroid) VALUES (2,NULL,0,4,?)",
        (catalog.pack_vec(b),))
    _face(conn, 1, "a" * 64, _unit(1, 0.98, 0, 0))   # dead between the two
    _face(conn, 2, "b" * 64, _unit(1, 0.05, 0, 0))   # clearly the first person
    conn.commit()

    assert people.adopt_unclustered(conn, quiet=True) == 1
    got = dict(conn.execute("SELECT face_id, person_id FROM faces").fetchall())
    assert got[1] is None, "an ambiguous face was filed under one of two people"
    assert got[2] == 1


def test_margin_is_configured_and_non_zero():
    assert people.ASSIGN_MIN_MARGIN > 0, (
        "without a margin, adoption files ambiguous faces and pollutes groups")


def test_adopt_only_touches_faces_with_no_group(tmp_path):
    """Adoption must never re-home a face that already belongs somewhere."""
    root, conn = _lib(tmp_path)
    conn.execute(
        "INSERT INTO people (person_id, name, locked, dim, centroid) VALUES (1,NULL,0,4,?)",
        (catalog.pack_vec(_unit(1, 1, 0, 0)),))
    conn.execute(
        "INSERT INTO people (person_id, name, locked, dim, centroid) VALUES (2,NULL,0,4,?)",
        (catalog.pack_vec(_unit(1, 1, 0, 0)),))
    _face(conn, 1, "a" * 64, _unit(1, 1, 0, 0), person_id=2)
    conn.commit()

    people.adopt_unclustered(conn, quiet=True)
    assert conn.execute("SELECT person_id FROM faces WHERE face_id=1").fetchone()[0] == 2


# ── the cascade guard ───────────────────────────────────────────────────────
def test_cascade_check_flags_a_lopsided_group(tmp_path):
    """12,840 vs 497 is a merge bug wearing a person's folder name."""
    root, conn = _lib(tmp_path)
    conn.execute("INSERT INTO people (person_id) VALUES (1)")
    conn.execute("INSERT INTO people (person_id) VALUES (2)")
    for i in range(100):
        _face(conn, i + 1, f"{i:064d}", _unit(1, 0, 0, 0), person_id=1)
    for i in range(5):
        _face(conn, 500 + i, f"{i + 900:064d}", _unit(0, 1, 0, 0), person_id=2)
    conn.commit()

    msg = people.check_for_cascade(conn)
    assert msg and "cascade" in msg
    assert "20x" in msg or "20 x" in msg or "20" in msg


def test_cascade_check_stays_quiet_on_a_normal_distribution(tmp_path):
    root, conn = _lib(tmp_path)
    conn.execute("INSERT INTO people (person_id) VALUES (1)")
    conn.execute("INSERT INTO people (person_id) VALUES (2)")
    for i in range(30):
        _face(conn, i + 1, f"{i:064d}", _unit(1, 0, 0, 0), person_id=1)
    for i in range(20):
        _face(conn, 500 + i, f"{i + 900:064d}", _unit(0, 1, 0, 0), person_id=2)
    conn.commit()
    assert people.check_for_cascade(conn) is None


def test_cascade_check_needs_two_groups(tmp_path):
    root, conn = _lib(tmp_path)
    conn.execute("INSERT INTO people (person_id) VALUES (1)")
    _face(conn, 1, "a" * 64, _unit(1, 0, 0, 0), person_id=1)
    conn.commit()
    assert people.check_for_cascade(conn) is None


# ── naming survives ─────────────────────────────────────────────────────────
def test_naming_locks_a_group_against_recluster(tmp_path):
    root, conn = _lib(tmp_path)
    conn.execute("INSERT INTO people (person_id) VALUES (1)")
    _face(conn, 1, "a" * 64, _unit(1, 0, 0, 0), person_id=1)
    _face(conn, 2, "b" * 64, _unit(1, 0.1, 0, 0), person_id=1)
    conn.commit()

    assert people.name(root, 1, "Anna") == 2
    row = conn.execute("SELECT name, locked, n_faces FROM people WHERE person_id=1").fetchone()
    assert (row["name"], row["locked"], row["n_faces"]) == ("Anna", 1, 2)


def test_merge_folds_groups_and_split_releases(tmp_path):
    root, conn = _lib(tmp_path)
    conn.execute("INSERT INTO people (person_id) VALUES (1)")
    conn.execute("INSERT INTO people (person_id) VALUES (2)")
    _face(conn, 1, "a" * 64, _unit(1, 0, 0, 0), person_id=1)
    _face(conn, 2, "b" * 64, _unit(1, 0.1, 0, 0), person_id=2)
    conn.commit()

    assert people.merge(root, 1, 2) == 1
    assert conn.execute("SELECT COUNT(*) FROM faces WHERE person_id=1").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM people WHERE person_id=2").fetchone()[0] == 0

    assert people.split(root, 1) == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM faces WHERE person_id IS NULL").fetchone()[0] == 2


# ── making groups nameable ──────────────────────────────────────────────────
def test_merge_candidates_suggests_but_never_acts(tmp_path):
    """Clustering always over-splits; the fix is a human looking, not a number.

    Measured on the real library the closest pair of large groups sits at 0.795
    and most fall under 0.55 — there is no threshold that separates "one person
    the clusterer split" from "two siblings". Merging on a number is how one
    group swallowed 12,840 faces.
    """
    root, conn = _lib(tmp_path)
    near_a, near_b = _unit(1, 0, 0.02), _unit(1, 0.02, 0)
    far = _unit(0, 1, 0)
    for pid, vec in ((1, near_a), (2, near_b), (3, far)):
        conn.execute("INSERT INTO people (person_id, name, locked) VALUES (?,NULL,0)",
                     (pid,))
        for k in range(12):
            _face(conn, pid * 100 + k, f"{pid}{k:063d}", vec, pid)
    conn.commit()

    pairs = people.merge_candidates(root, min_photos=5)
    assert {p["a"] for p in pairs} | {p["b"] for p in pairs} == {1, 2}, pairs
    assert pairs[0]["similarity"] > 0.9

    # …and nothing was merged.
    assert conn.execute("SELECT COUNT(DISTINCT person_id) FROM faces").fetchone()[0] == 3


def test_merge_candidates_reads_the_stored_centroid(tmp_path):
    """``people.centroid`` is what clustering assigns by; re-averaging every face of
    the largest groups on each call only repeated it (and ignored a named group's
    frozen centroid)."""
    root, conn = _lib(tmp_path)
    stored = _unit(1, 0, 0)
    # The faces themselves are orthogonal: only the stored centroids can pair them.
    for pid, vec in ((1, _unit(0, 1, 0)), (2, _unit(0, 0, 1))):
        conn.execute(
            "INSERT INTO people (person_id, name, locked, dim, centroid) VALUES (?,NULL,1,3,?)",
            (pid, catalog.pack_vec(stored)))
        for k in range(6):
            _face(conn, pid * 100 + k, f"{pid}{k:063d}", vec, pid)
    conn.commit()

    pairs = people.merge_candidates(root, min_photos=5)
    assert [(p["a"], p["b"]) for p in pairs] == [(1, 2)], pairs


def test_contact_sheet_labels_every_row_with_the_id_that_names_it(tmp_path):
    """`people list` prints ids and counts, which says nothing about who anyone is.

    3,491 groups stayed anonymous and `by-person` filled with `person-<id>`
    folders. Naming needs seeing.
    """
    from PIL import Image

    root, conn = _lib(tmp_path)
    (root / "pics").mkdir()
    conn.execute("INSERT INTO people (person_id, name, locked) VALUES (1,NULL,0)")
    for k in range(6):
        sha = f"{k:064d}"
        p = root / "pics" / f"{k}.jpg"
        Image.new("RGB", (200, 200), (k * 30, 80, 120)).save(p)
        conn.execute("""INSERT INTO files (path, root, rel, name, ext, size, mtime,
                                           sha256, present, first_seen)
                        VALUES (?,?,?,?,'.jpg',10,0,?,1,0)""",
                     (str(p), str(root), f"pics/{k}.jpg", f"{k}.jpg", sha))
        _face(conn, k, sha, _unit(1, 0, 0), 1)
    conn.commit()

    out = tmp_path / "sheet.jpg"
    stats = people.contact_sheet(root, out, limit=10, per_group=4, thumb=64,
                                 min_photos=3)
    assert stats["groups"] == 1 and stats["faces"] == 4
    assert out.exists()
    with Image.open(out) as im:
        assert im.size[0] > 64


def test_a_group_below_min_photos_is_not_worth_a_row(tmp_path):
    root, conn = _lib(tmp_path)
    conn.execute("INSERT INTO people (person_id, name, locked) VALUES (1,NULL,0)")
    _face(conn, 1, "a" * 64, _unit(1, 0, 0), 1)
    conn.commit()
    assert people.contact_sheet(root, tmp_path / "s.jpg", min_photos=5)["groups"] == 0


# ── one moment repeated ─────────────────────────────────────────────────────
def test_a_burst_of_one_moment_is_told_apart_from_a_person(tmp_path):
    """Measured on the real library: people 0.42-0.53 tight / 0.14-0.15 spread;
    bursts 0.86-0.93 / 0.002-0.004. A person varies across years; a burst does not.
    """
    root, conn = _lib(tmp_path)
    rng = np.random.default_rng(3)

    # A real person: same identity, but pose/light/framing move.
    conn.execute("INSERT INTO people (person_id, name, locked) VALUES (1,NULL,0)")
    base = _unit(1, 0.2, 0.1)
    for k in range(30):
        v = base + rng.normal(0, 0.45, size=3).astype("float32")
        conn.execute("""INSERT INTO faces (face_id, sha256, x, y, w, h, score,
                                           rotation, engine, dim, vec, person_id)
                        VALUES (?,?,?,?,?,?,0.9,0,'t',3,?,1)""",
                     (k, f"a{k:063d}", 0.1 + rng.normal(0, 0.2), 0.1 + rng.normal(0, 0.2),
                      0.2 + rng.normal(0, 0.1), 0.2 + rng.normal(0, 0.1),
                      catalog.pack_vec(v / np.linalg.norm(v))))

    # A burst: the same frame thirty times, the box barely moving.
    conn.execute("INSERT INTO people (person_id, name, locked) VALUES (2,NULL,0)")
    for k in range(30):
        v = base + rng.normal(0, 0.01, size=3).astype("float32")
        conn.execute("""INSERT INTO faces (face_id, sha256, x, y, w, h, score,
                                           rotation, engine, dim, vec, person_id)
                        VALUES (?,?,?,?,?,?,0.9,0,'t',3,?,2)""",
                     (1000 + k, f"b{k:063d}", 0.30 + rng.normal(0, 0.001),
                      0.30 + rng.normal(0, 0.001), 0.25 + rng.normal(0, 0.001),
                      0.25 + rng.normal(0, 0.001),
                      catalog.pack_vec(v / np.linalg.norm(v))))
    conn.commit()

    flagged = {g["person_id"] for g in people.degenerate_groups(root, min_photos=20)}
    assert flagged == {2}, f"expected only the burst, got {flagged}"


def test_it_is_not_sold_as_a_non_face_detector():
    """The name and the doc have to say what it does, because the obvious
    reading is wrong: rendering put five REAL people above the poster that
    inspired it (0.925 vs 0.719).
    """
    doc = people.degenerate_groups.__doc__ or ""
    assert "not a non-face detector" in doc.lower()
    assert people.DEGENERATE_MIN_TIGHTNESS >= 0.75, (
        "below this, ordinary people with a consistent look get flagged")


def test_cluster_refuses_a_noise_face_between_two_named_people(tmp_path, monkeypatch):
    """Regression: re-attaching noise to locked people took argmax with no margin.

    Adoption only looks at faces still unassigned, so a coin-flip made here was
    permanent and contaminated a human-curated group.
    """
    pytest.importorskip("sklearn.cluster")  # an optional dependency (vision)
    import sklearn.cluster

    class _AllNoise:
        def __init__(self, **_kw):
            pass

        def fit_predict(self, mat):
            return np.full(len(mat), -1)

    monkeypatch.setattr(sklearn.cluster, "HDBSCAN", _AllNoise)
    root, conn = _lib(tmp_path)
    for pid, cen in ((1, _unit(1, 0, 0, 0)), (2, _unit(0, 1, 0, 0))):
        conn.execute("INSERT INTO people (person_id, name, locked, dim, centroid) "
                     "VALUES (?,?,1,4,?)", (pid, f"p{pid}", catalog.pack_vec(cen)))
    _face(conn, 1, "a" * 64, _unit(1, 0.98, 0, 0))   # dead between the two
    _face(conn, 2, "b" * 64, _unit(1, 0.05, 0, 0))   # clearly the first person
    conn.commit()

    people.cluster(root, adopt=False, quiet=True)
    got = dict(conn.execute("SELECT face_id, person_id FROM faces").fetchall())
    assert got[1] is None, "an ambiguous noise face was filed under a named person"
    assert got[2] == 1


def test_adopt_keeps_a_locked_centroid_frozen(tmp_path):
    """Regression: adoption re-averaged every centroid, the named ones included.

    A locked person's centroid is human curation; letting it drift toward each
    run's adoptees recreates the merge cascade that locking prevents.
    """
    root, conn = _lib(tmp_path)
    frozen = catalog.pack_vec(_unit(1, 0, 0, 0))
    conn.execute("INSERT INTO people (person_id, name, locked, dim, centroid, n_faces) "
                 "VALUES (1,'Ann',1,4,?,1)", (frozen,))
    conn.execute("INSERT INTO people (person_id, name, locked, dim, centroid) "
                 "VALUES (2,NULL,0,4,?)", (catalog.pack_vec(_unit(0, 0, 1, 0)),))
    _face(conn, 1, "a" * 64, _unit(1, 0, 0, 0), person_id=1)
    _face(conn, 2, "b" * 64, _unit(1, 0.6, 0, 0))     # adopted by Ann
    _face(conn, 3, "c" * 64, _unit(0, 0, 1, 0), person_id=2)
    _face(conn, 4, "d" * 64, _unit(0, 0.6, 1, 0))     # adopted by the unlocked group
    conn.commit()

    assert people.adopt_unclustered(conn, quiet=True) == 2
    ann = conn.execute("SELECT centroid, n_faces FROM people WHERE person_id=1").fetchone()
    assert ann["centroid"] == frozen, "a locked centroid drifted"
    assert ann["n_faces"] == 2
    other = conn.execute("SELECT centroid FROM people WHERE person_id=2").fetchone()
    assert other["centroid"] != catalog.pack_vec(_unit(0, 0, 1, 0)), \
        "an unlocked group's centroid must still follow its members"


def test_tightness_matches_the_pairwise_mean_without_a_square_matrix(monkeypatch):
    """Regression: tightness built an N×N matrix — over 2 GB for a 12,840-face group."""
    rng = np.random.default_rng(7)
    vecs = rng.normal(size=(60, 16)).astype("float32")
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
    iu = np.triu_indices(len(vecs), 1)
    brute = float((vecs @ vecs.T)[iu].mean())

    def _no_square(*_a, **_k):
        raise AssertionError("tightness must not build an N×N index")

    monkeypatch.setattr(np, "triu_indices", _no_square)
    assert abs(people._mean_pairwise_cosine(vecs) - brute) < 1e-5
def test_reclustering_folds_new_faces_into_an_existing_unnamed_group(tmp_path):
    """Regression: a second run left old faces in their group and made a duplicate.

    Faces from the first run kept their unnamed `person_id`, so new faces that
    clustered with them were given a second person row for the same person.
    """
    root, conn = _lib(tmp_path)
    rng = np.random.default_rng(7)

    def near(axis, fid):
        v = np.zeros(8, dtype="float32")
        v[axis] = 1.0
        v += rng.normal(0, 0.01, 8).astype("float32")
        _face(conn, fid, f"{fid:064d}", v / np.linalg.norm(v))

    for fid in range(1, 5):
        near(0, fid)
    for fid in range(5, 9):
        near(1, fid)
    conn.commit()
    people.cluster(root, adopt=False, quiet=True)
    assert conn.execute("SELECT COUNT(*) FROM people").fetchone()[0] == 2

    for fid in range(9, 12):
        near(0, fid)
    conn.commit()
    people.cluster(root, adopt=False, quiet=True)
    groups = conn.execute(
        "SELECT person_id, COUNT(*) n FROM faces GROUP BY person_id ORDER BY n DESC"
    ).fetchall()
    assert [g["n"] for g in groups] == [7, 4], [tuple(g) for g in groups]
    assert conn.execute("SELECT COUNT(*) FROM people").fetchone()[0] == 2


def test_reclustering_keeps_a_named_person(tmp_path):
    root, conn = _lib(tmp_path)
    conn.execute("INSERT INTO people (person_id, name, locked) VALUES (1, 'Anna', 1)")
    for fid in range(1, 4):
        _face(conn, fid, f"{fid:064d}", _unit(1, 0.01 * fid, 0, 0), person_id=1)
    conn.commit()
    people.cluster(root, adopt=False, quiet=True)
    assert conn.execute(
        "SELECT COUNT(*) FROM faces WHERE person_id=1").fetchone()[0] == 3
    assert conn.execute("SELECT name FROM people WHERE person_id=1").fetchone()[0] == "Anna"
