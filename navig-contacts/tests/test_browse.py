"""Read-only browsing of a book — what the desktop Contacts tab shows."""

from __future__ import annotations

import sqlite3

import pytest
from conftest import write_vcf

from navig_contacts.engine import browse
from navig_contacts.engine import db as db_mod
from navig_contacts.engine.merge import absorb
from navig_contacts.engine.vcf_import import import_vcf


def _fill(tmp_path, cards):
    with db_mod.get_db() as conn:
        import_vcf(write_vcf(tmp_path / "book.vcf", cards), conn, "s1",
                   source_label="phone-backup.vcf")


_PEOPLE = [
    "FN:Anna Petrova\nN:Petrova;Anna;;;\nTEL:+33678488684\nEMAIL:anna@example.org",
    "FN:Boris Ivanov\nN:Ivanov;Boris;;;\nTEL:+33610438304",
    "FN:Clara Email\nN:Email;Clara;;;\nEMAIL:clara@example.org",
]


def test_stats_and_tiers_match_what_was_imported(book, tmp_path):
    _fill(tmp_path, _PEOPLE)
    with browse.open_book_readonly(book) as conn:
        s = browse.stats(conn)
    assert s["total"] == 3
    assert s["tiers"] == {"verified": 2, "email": 1}


def test_a_page_filters_by_tier_and_pages_with_a_total(book, tmp_path):
    _fill(tmp_path, _PEOPLE)
    conn = browse.open_book_readonly(book)
    page = browse.list_page(conn, tier="verified", limit=1)
    assert page["total"] == 2
    assert [i["display_name"] for i in page["items"]] == ["Anna Petrova"]
    nxt = browse.list_page(conn, tier="verified", offset=1, limit=1)
    assert [i["display_name"] for i in nxt["items"]] == ["Boris Ivanov"]
    assert nxt["items"][0]["routes"] == [{"network": "sms", "address": "+33610438304"}]
    with pytest.raises(ValueError):
        browse.list_page(conn, tier="nonsense")


@pytest.mark.parametrize("query", ["petrova", "+33 6 78 48 86 84", "anna@example.org"])
def test_search_matches_by_name_phone_or_email(book, tmp_path, query):
    _fill(tmp_path, _PEOPLE)
    page = browse.list_page(browse.open_book_readonly(book), q=query)
    assert page["total"] == 1
    assert page["items"][0]["display_name"] == "Anna Petrova"


def test_detail_carries_identifiers_sources_and_merge_history(book, tmp_path):
    _fill(tmp_path, _PEOPLE)
    with db_mod.get_db() as conn:
        a = conn.execute("SELECT id FROM contacts WHERE alias='p:33678488684'").fetchone()[0]
        b = conn.execute("SELECT id FROM contacts WHERE alias='p:33610438304'").fetchone()[0]
        absorb(conn, a, b, "s1", "same person")

    conn = browse.open_book_readonly(book)
    d = browse.detail(conn, "@p:33678488684")
    assert d["contact"]["tier"] == "verified"
    kinds = {(i["kind"], i["value_norm"]) for i in d["identifiers"]}
    assert ("phone", "+33610438304") in kinds and ("email", "anna@example.org") in kinds
    assert all(i["source_file"] for i in d["identifiers"])
    assert d["merges"][0]["merged_alias"] == "p:33610438304"
    assert d["merges"][0]["reason"] == "same person"
    # The absorbed alias points at the survivor instead of claiming not to exist.
    assert browse.detail(conn, "p:33610438304") == {"redirect": "p:33678488684"}
    assert browse.detail(conn, "nobody") is None


def test_a_book_from_before_the_merged_schema_still_shows_its_merges(book, tmp_path):
    """Imports done with the space-local tool named the absorbed record `merged_uid`."""
    _fill(tmp_path, _PEOPLE)
    raw = sqlite3.connect(book)
    raw.execute("ALTER TABLE merge_log RENAME COLUMN merged_alias TO merged_uid")
    cid = raw.execute("SELECT id FROM contacts WHERE alias='p:33678488684'").fetchone()[0]
    raw.execute("INSERT INTO merge_log (surviving_id, merged_uid, reason) VALUES (?, ?, ?)",
                (cid, "f:someone", "split"))
    raw.commit()
    raw.close()
    d = browse.detail(browse.open_book_readonly(book), "p:33678488684")
    assert d["merges"][0]["merged_alias"] == "f:someone"


def test_a_missing_book_is_reported_and_never_created(tmp_path):
    path = tmp_path / "absent" / "contacts.db"
    with pytest.raises(browse.BookNotFound):
        browse.open_book_readonly(path)
    assert not path.exists()


def test_the_readonly_connection_refuses_writes(book):
    conn = browse.open_book_readonly(book)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM contacts")


def test_two_books_are_read_side_by_side_without_global_state(space_book, tmp_path):
    with db_mod.get_db() as conn:  # global book: one person
        import_vcf(write_vcf(tmp_path / "g.vcf", [_PEOPLE[1]]), conn, "g")
    db_mod.use_book(space_book / db_mod.BOOK_FILENAME)
    with db_mod.get_db() as conn:  # the space's book: three people
        import_vcf(write_vcf(tmp_path / "s.vcf", _PEOPLE), conn, "s")
    db_mod.use_book(None)

    space = browse.open_book_readonly(browse.book_for("a-space"))
    glob = browse.open_book_readonly(browse.book_for("global"))
    assert browse.stats(space)["total"] == 3
    assert browse.stats(glob)["total"] == 1
    assert db_mod.book_path() == db_mod.global_book_path()  # nothing was pinned

    books = {b["id"]: b["count"] for b in browse.list_books()}
    assert books == {"global": 1, "a-space": 3}
    with pytest.raises(browse.BookNotFound):
        browse.book_for("no-such-space")
