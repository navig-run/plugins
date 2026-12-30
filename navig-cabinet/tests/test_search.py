"""navig_cabinet.search — the library search the agent's search_all calls."""

from __future__ import annotations

import os

import pytest

from navig_cabinet import deck_routes as R
from navig_cabinet import keys
from navig_cabinet.ingest import add_path
from navig_cabinet.search import search
from navig_cabinet.store import Cabinet


@pytest.fixture(autouse=True)
def _no_session():
    R._session.update(master=None, root=None, last=0.0)
    yield
    R._session.update(master=None, root=None, last=0.0)


@pytest.fixture
def filled(cab, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    doc = src / "passport.pdf"
    doc.write_bytes(os.urandom(40))
    item = add_path(cab, doc, read_text=False, category="identity").item
    cab.close()
    with Cabinet.open(cab.root) as c:
        c.update(item.id, title="Passport scan", notes="renew before 2031")
    return item


def test_no_cabinet_is_reported_as_missing():
    assert search("passport") == {"status": "missing", "items": []}


def test_finds_by_title_and_never_returns_full_text(filled):
    out = search("passport")
    assert out["status"] == "ok"
    assert [i["id"] for i in out["items"]] == [filled.id]
    assert "text" not in out["items"][0]


def test_all_terms_must_match_and_blank_query_is_empty(filled):
    assert search("passport tax")["items"] == []
    assert search("   ") == {"status": "ok", "items": []}


def test_a_locked_cabinet_says_so_until_unlocked(filled, root):
    with Cabinet.open(root) as c:
        keys.set_passphrase(root, c.master_key, "pw")
    assert search("passport") == {"status": "locked", "items": []}
