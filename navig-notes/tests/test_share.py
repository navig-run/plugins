"""Space-shared notes: round-trip fidelity, revision merge, safe files, Space resolution, CLI.

Every test passes an explicit ``--space`` tmp path or mocks the active-space resolvers —
no test may reach the operator's real Space folders (the adhoc-probe lesson).
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import dock_note
from navig_notes import _space, frontmatter, share
from navig_notes.commands.notes import app

runner = CliRunner()


def run(*args: str):
    return runner.invoke(app, list(args), env={"COLUMNS": "120"})


def raw_note(rid: str = "note-1", **over) -> dict:
    note = dock_note(rid, body="first line\n\n---\na horizontal rule in the body", scope="page")
    note.update({"title": 'A: "quoted" #hash title', "tags": ["work", "a,b"], "color": "blue",
                 "state": "minimized", "z": 7, "updatedAt": 1_700_000_100_000})
    note.update(over)
    return note


# ── frontmatter ────────────────────────────────────────────────────────────────

def test_frontmatter_round_trips_meta_and_body():
    meta = {"id": "a b/c", "rev": 3, "title": "t: with colon", "tags": ["x", "y,z"],
            "geom": {"x": 1, "y": 2, "w": 300, "h": 220}, "share": "agent", "ok": True, "skip": None}
    text = frontmatter.format_header(meta) + "\n" + "body\n\n---\nrule\nend"
    back, body = frontmatter.parse_header(text)
    assert back == {k: v for k, v in meta.items() if v is not None}
    assert body == "body\n\n---\nrule\nend"


def test_frontmatter_rejects_unfinished_or_missing_fences():
    with pytest.raises(ValueError):
        frontmatter.parse_header("no fence at all")
    with pytest.raises(ValueError):
        frontmatter.parse_header("---\nid: x\nno closing here")


# ── file mapping ───────────────────────────────────────────────────────────────

def test_safe_filename_cannot_escape_and_keeps_the_id_in_content():
    for hostile in ["../../etc/passwd", 'a/b\\c:d*e?"g<>|h', "кон", "x" * 300, "con", "  . "]:
        name = share.safe_filename(hostile)
        assert name.endswith(".md")
        assert "/" not in name and "\\" not in name and ".." not in name.replace("..", "")
        assert not name.startswith(".")
    assert share.safe_filename("plain-id_1.2") == "plain-id_1.2.md"


def test_push_file_holds_every_field_but_no_personal_reminder(store, tmp_path):
    note = raw_note(remindAt=1_900_000_000_000, remindedAt=1_900_000_001_000, share="agent")
    store.upsert(note, origin="dock", share="agent")
    res = share.push(store, tmp_path)
    assert res["written"] == 1 and res["changed"] == 1 and res["orphans"] == []
    text = (tmp_path / ".navig" / "notes" / share.safe_filename("note-1")).read_text(encoding="utf-8")
    meta, body = frontmatter.parse_header(text)
    assert meta["id"] == "note-1" and meta["share"] == "agent" and meta["geom"]["w"] == 300
    assert "remindAt" not in meta and "remindedAt" not in meta, "reminders are personal"
    assert body == note["body"], "the body travels byte for byte"


def test_pull_restores_every_field_ids_and_shares(store, tmp_path):
    note = raw_note()
    store.upsert(note, origin="dock", share="agent")
    share.push(store, tmp_path)

    # Re-pulling into the SAME store is idempotent — nothing added, nothing bumped.
    store2 = _fresh(store)
    res = share.pull(store2, tmp_path)
    assert res == {"added": 0, "updated": 0, "unchanged": 1, "stale": 0, "invalid": 0}, res
    # And into an EMPTY store every field comes back (a second machine's first pull).
    wipe(store2)
    res = share.pull(store2, tmp_path)
    assert res["added"] == 1, res
    back = store2.get("note-1")
    for field in ("id", "rev", "scope", "pageKey", "siteKey", "sourceUrl", "sourceTitle",
                  "title", "color", "state", "tags", "geom", "z", "createdAt", "updatedAt", "body"):
        assert back[field] == note[field], field
    assert back["origin"] == "space", "the Dock shows it as from NAVIG"
    assert back["share"] == "agent", "the sharing level travels"


def _fresh(store) -> object:
    """A second handle on the same DB file (what a second CLI run would open)."""
    from navig_notes.store import NoteStore

    return NoteStore(store.db_path)


# ── the revision merge (same rule as the Dock sync) ────────────────────────────

def test_revision_lww_both_directions(store, tmp_path):
    store.upsert(raw_note(), origin="dock")
    share.push(store, tmp_path)
    path = tmp_path / ".navig" / "notes" / "note-1.md"

    # NAVIG ahead → a pull leaves it alone (file is older).
    store.upsert(raw_note(rev=2, body="edited in NAVIG"), origin="dock")
    assert share.pull(store, tmp_path)["stale"] == 1
    assert store.get("note-1")["body"] == "edited in NAVIG"

    # The Space file ahead → pull applies it.
    meta, body = frontmatter.parse_header(path.read_text(encoding="utf-8"))
    meta["rev"] = 5
    path.write_text(frontmatter.format_header(meta) + "\n" + "edited in the Space", encoding="utf-8")
    res = share.pull(store, tmp_path)
    assert res["updated"] == 1 and res["stale"] == 0
    assert store.get("note-1")["body"] == "edited in the Space"
    assert store.get("note-1")["rev"] == 5


def test_orphans_are_reported_never_deleted(store, tmp_path):
    store.upsert(raw_note("o1"), origin="dock")
    share.push(store, tmp_path)
    store.delete("o1")
    res = share.push(store, tmp_path)
    assert res["written"] == 0 and res["orphans"] == ["o1.md"]
    assert (tmp_path / ".navig" / "notes" / "o1.md").exists(), "an orphan is never deleted"
    st = share.status(store, tmp_path)
    assert st["orphans"] == 1 and st["live"] == 0


def test_push_skips_unchanged_content(store, tmp_path):
    store.upsert(raw_note(), origin="dock")
    assert share.push(store, tmp_path)["changed"] == 1
    assert share.push(store, tmp_path)["changed"] == 0, "a re-push rewrites nothing"


def test_invalid_files_are_counted_not_crashed(store, tmp_path):
    notes_dir = tmp_path / ".navig" / "notes"
    notes_dir.mkdir(parents=True)
    (notes_dir / "junk.md").write_text("no frontmatter", encoding="utf-8")
    (notes_dir / "empty.md").write_text("---\nno id here\n---\nbody", encoding="utf-8")
    res = share.pull(store, tmp_path)
    assert res["invalid"] == 2 and res["added"] == 0
    st = share.status(store, tmp_path)
    assert st["invalid"] == 2


# ── Space resolution (operator folders never touched) ──────────────────────────

def test_space_root_never_treats_the_global_config_dir_as_a_space(tmp_path, monkeypatch):
    """Walking up from under the user's home must not pick ~/.navig — push would write
    a nonsense ~/.navig/.navig/notes/ folder into the operator's config."""
    monkeypatch.setattr(_space, "_core_resolvers", lambda: (None, None))
    under_home = Path.home() / ".some-dir-for-this-test" / "deep"
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(under_home))
    monkeypatch.delenv("NAVIG_SPACE", raising=False)
    with pytest.raises(ValueError, match="No Space here"):
        _space.space_root(None)


def test_space_root_accepts_a_path_and_walks_up_for_navig(tmp_path, monkeypatch):
    assert _space.space_root(str(tmp_path)) == tmp_path  # an existing path, no core lookup
    nested = tmp_path / "work" / "deep"
    nested.mkdir(parents=True)
    (tmp_path / ".navig").mkdir()
    monkeypatch.setattr(_space, "_core_resolvers", lambda: (None, None))
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(nested))
    monkeypatch.delenv("NAVIG_SPACE", raising=False)
    assert _space.space_root(None) == tmp_path, "the nearest .navig wins"


def test_space_root_unknown_name_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setattr(_space, "_core_resolvers", lambda: (None, None))
    with pytest.raises(ValueError, match="No Space named"):
        _space.space_root("no-such-space-anywhere")
    monkeypatch.setattr(_space, "_core_resolvers",
                        lambda: (lambda: "active", lambda name, cwd: type("C", (), {"path": None})()))
    # The nested dir must sit OUTSIDE every repo: pytest's temp root lives under
    # <repo>/.dev/tmp (core/conftest.py), and the repo's own .navig counts as a Space —
    # walking up from inside the checkout then finds it and never raises. The system
    # temp dir has no .navig above it (home and the global config dir are excluded
    # by space_root itself).
    outside = Path(tempfile.gettempdir()) / "navig-notes-space-root" / "empty" / "nested"
    outside.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(outside))
    with pytest.raises(ValueError, match="No Space here"):
        _space.space_root(None)  # active resolves to nothing, and nothing above has .navig
    assert _space.notes_dir(tmp_path) == tmp_path / ".navig" / "notes"


# ── the CLI ────────────────────────────────────────────────────────────────────

def test_cli_share_round_trip(store, tmp_path):
    store.upsert(raw_note(), origin="dock")
    r = run("share", "push", "--space", str(tmp_path), "--json")
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["written"] == 1

    other = _fresh(store)
    wipe(other)
    r = run("share", "pull", "--space", str(tmp_path), "--json")
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["added"] == 1
    assert other.get("note-1")["body"] == raw_note()["body"]

    r = run("share", "status", "--space", str(tmp_path))
    assert r.exit_code == 0 and "Files in the Space" in r.output and "1" in r.output

    # A non-path-like name that resolves to nothing: usage error, exit 2.
    # (A path-like value is accepted even when missing — push just creates it.)
    r = run("share", "push", "--space", "zzzz-no-such-space-anywhere")
    assert r.exit_code == 2, "a name that is neither a Space nor a path is a usage error"


def wipe(store) -> None:
    """Empty the store like a second machine's first run.

    NOT `store.delete()` — that writes a tombstone (by design: the Dock sync must see the
    delete), and a tombstone then refuses the pull as older.
    """
    with store.transaction() as conn:
        conn.execute("DELETE FROM notes")
