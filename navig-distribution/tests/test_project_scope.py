"""Project scope — by-id isolation and per-project idempotency.

Two defects these pin: the idempotency key used to omit the project (so one
project could be handed another project's publication row), and every by-id
read/write was unscoped (a stale UI context could edit another project's draft).
"""

from __future__ import annotations

import pytest

from navig_distribution import seed, service
from navig_distribution.store import DistributionStore


def _store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


def _shared_identity(store: DistributionStore) -> None:
    # Mirrors deck_routes.handle_identity_create's shape; project-less = shared.
    store.save_identity({
        "id": "shared-voice", "project_id": None, "label": "Shared voice",
        "kind": "world", "platforms": [], "languages": ["en"], "voice": {},
        "restrictions": [], "disclosure": None, "note": None, "authorized": 1,
        "account_ref": None,
    })


def _identical_content(store: DistributionStore, project_id: str) -> dict:
    return service.create_content({
        "project_id": project_id,
        "channel_id": "devto-community",
        "title": "Identical bytes in both projects",
        "blocks": [
            {"kind": "headline", "text": "Identical bytes in both projects"},
            {"kind": "intro", "text": "The same reader-facing bytes, deliberately."},
            {"kind": "cta", "text": "https://schema.cx/?ref=scope-test"},
        ],
        "meta": {"canonical_url": "https://schema.cx/?ref=scope-test"},
    }, store)


def _prepare(store, project_id: str, content_id: str):
    return service.prepare_publication({
        "project_id": project_id, "channel_id": "devto-community",
        "content_id": content_id, "identity_id": "shared-voice",
    }, store)


def test_identical_acts_in_two_projects_are_two_rows(tmp_path):
    store = _store(tmp_path)
    _shared_identity(store)
    schema_content = _identical_content(store, "schema")
    navig_content = _identical_content(store, "navig")
    assert schema_content["content_hash"] == navig_content["content_hash"]

    first = _prepare(store, "schema", schema_content["id"])
    second = _prepare(store, "navig", navig_content["id"])
    assert first["created"] is True and second["created"] is True
    assert first["publication"]["id"] != second["publication"]["id"], (
        "byte-identical acts in different projects must be two journal rows"
    )

    # Re-preparing each project returns ITS row, never the other project's.
    again = _prepare(store, "navig", navig_content["id"])
    assert again["created"] is False
    assert again["publication"]["id"] == second["publication"]["id"]
    assert again["publication"]["project_id"] == "navig"


def test_by_id_operations_from_another_project_answer_not_found(tmp_path):
    store = _store(tmp_path)
    _shared_identity(store)
    content = _identical_content(store, "schema")
    block_id = str(content["blocks"][0]["id"])

    with pytest.raises(KeyError, match="not found in project navig"):
        service.review_content(content["id"], store, project_id="navig")
    with pytest.raises(KeyError, match="not found in project navig"):
        service.update_block(content["id"], block_id, text="tampered",
                             store=store, project_id="navig")
    with pytest.raises(KeyError, match="not found in project navig"):
        service.update_document(content["id"], {"title": "nope"},
                                store=store, project_id="navig")

    # The owning project still works, and nothing was written by the refusals.
    report = service.review_content(content["id"], store, project_id="schema")
    assert "quality" in report
    assert store.get_content(content["id"])["title"] != "nope"


def test_publication_writes_from_another_project_answer_not_found(tmp_path):
    store = _store(tmp_path)
    _shared_identity(store)
    content = _identical_content(store, "schema")
    prepared = _prepare(store, "schema", content["id"])
    pub_id = prepared["publication"]["id"]

    for call in (
        lambda: service.approve_publication(pub_id, by="tests", store=store,
                                             project_id="navig"),
        lambda: service.reject_publication(pub_id, by="tests", reason="x",
                                           store=store, project_id="navig"),
        lambda: service.publish(pub_id, store=store, project_id="navig",
                                social_publish=lambda **kw: {"ok": False}),
        lambda: service.mark_published(pub_id, url="https://dev.to/x", store=store,
                                       project_id="navig"),
        lambda: service.verify_publication(pub_id, store=store, project_id="navig"),
    ):
        with pytest.raises(KeyError, match="not found in project navig"):
            call()

    assert store.get_publication(pub_id)["status"] == prepared["publication"]["status"]
