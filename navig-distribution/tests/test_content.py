"""The block editor: one block per edit, every edit recoverable, hashes binding."""

from __future__ import annotations

import pytest

from navig_distribution import content as content_mod
from navig_distribution import seed, service
from navig_distribution.store import DistributionStore


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


def _draft(store: DistributionStore) -> dict:
    return service.create_content({
        "project_id": "schema",
        "channel_id": "newrpg",
        "title": "A world drawn on the map of your city",
        "blocks": [
            {"kind": "headline", "text": "A world drawn on the map of your city"},
            {"kind": "intro", "text": "Schema is a persistent civic world over real cities."},
            {"kind": "paragraph", "text": "Citizens join a Zone and accept a Mission."},
            {"kind": "cta", "text": "https://schema.cx"},
        ],
    }, store)


def test_editing_one_block_leaves_every_other_block_untouched(store):
    doc = _draft(store)
    before = {b["id"]: b["text"] for b in doc["blocks"]}
    target = doc["blocks"][2]
    after = service.update_block(doc["id"], target["id"], text="Citizens join a Zone, then accept a Mission.", store=store)

    assert {b["id"]: b["text"] for b in after["blocks"] if b["id"] != target["id"]} == {
        block_id: text for block_id, text in before.items() if block_id != target["id"]
    }
    assert after["version"] == 2
    assert after["content_hash"] != doc["content_hash"]


def test_every_edit_leaves_a_recoverable_version(store):
    doc = _draft(store)
    block_id = doc["blocks"][1]["id"]
    service.update_block(doc["id"], block_id, text="First rewrite.", store=store)
    latest = service.update_block(doc["id"], block_id, text="Second rewrite.", store=store)

    versions = store.list_versions(doc["id"])
    assert [v["version"] for v in versions] == [3, 2, 1]

    restored = service.restore_version(doc["id"], 1, store=store)
    assert restored["blocks"][1]["text"] == doc["blocks"][1]["text"]
    assert restored["version"] == latest["version"] + 1


def test_regenerating_one_block_does_not_rewrite_the_article(store):
    doc = _draft(store)
    target = doc["blocks"][2]["id"]
    others = {b["id"]: b["text"] for b in doc["blocks"] if b["id"] != target}

    result = service.regenerate_block(
        doc["id"], target, action="shorten",
        generate=lambda messages: "Citizens join a Zone and take a Mission.",
        store=store)

    assert {b["id"]: b["text"] for b in result["blocks"] if b["id"] != target} == others
    assert result["blocks"][2]["text"] == "Citizens join a Zone and take a Mission."


def test_three_alternatives_are_returned_but_only_one_is_applied(store):
    doc = _draft(store)
    target = doc["blocks"][2]["id"]
    result = service.regenerate_block(
        doc["id"], target, action="three-alternatives",
        generate=lambda messages: "First option.\n\nSecond option.\n\nThird option.",
        store=store)
    assert len(result["alternatives"]) == 3
    assert result["blocks"][2]["text"] == result["alternatives"][0]


def test_a_non_text_block_is_not_regenerated(store):
    doc = _draft(store)
    media = content_mod.make_block("media", "screenshot")
    updated = service.update_document(doc["id"], {"blocks": doc["blocks"] + [media]}, store=store)
    with pytest.raises(ValueError):
        service.regenerate_block(updated["id"], media["id"], store=store)


def test_content_hash_covers_title_blocks_and_destination_meta():
    blocks = [content_mod.make_block("paragraph", "body")]
    base = content_mod.content_hash("Title", blocks, {"canonical_url": "https://schema.cx/?ref=newrpg"})
    assert base != content_mod.content_hash("Title!", blocks, {"canonical_url": "https://schema.cx/?ref=newrpg"})
    assert base != content_mod.content_hash("Title", blocks, {"canonical_url": "https://schema.cx/?ref=other"})
    # an internal field that the destination never sees must not move the hash
    assert base == content_mod.content_hash(
        "Title", blocks, {"canonical_url": "https://schema.cx/?ref=newrpg", "editor_note": "later"})


def test_translation_creates_a_new_document_and_keeps_the_source(store):
    doc = _draft(store)
    translated = service.translate_content(
        doc["id"], "fr", generate=lambda messages: "Les citoyens rejoignent une Zone.", store=store)

    assert translated["id"] != doc["id"]
    assert translated["locale"] == "fr"
    assert translated["meta"]["translated_from"] == doc["id"]
    source = store.get_content(doc["id"])
    assert source["locale"] == "en"
    assert source["blocks"] == doc["blocks"]


def test_translation_refuses_a_language_the_project_does_not_publish(store):
    service.update_project("navig", {"languages": ["en"]}, store)
    navig_doc = service.create_content({"project_id": "navig", "channel_id": None}, store)
    with pytest.raises(ValueError):
        service.translate_content(navig_doc["id"], "ru", generate=lambda m: "x", store=store)


def test_a_published_document_can_no_longer_be_edited(store):
    doc = _draft(store)
    store.save_content({**doc, "status": "PUBLISHED"}, reason="mark published")
    with pytest.raises(ValueError):
        service.update_block(doc["id"], doc["blocks"][1]["id"], text="too late", store=store)


def test_imported_draft_splits_into_editable_blocks(store):
    imported = next(c for c in store.list_contents("schema") if c["legacy_id"])
    full = store.get_content(imported["id"])
    assert all(block["id"] for block in full["blocks"])
    rebuild = "\n\n".join(
        block["text"] for block in full["blocks"] if block["kind"] != "headline")
    assert "Schema" in rebuild or "world" in rebuild.lower()
