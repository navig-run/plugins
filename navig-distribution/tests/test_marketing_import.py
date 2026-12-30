"""Importing a written article package as editable drafts."""

from __future__ import annotations

from pathlib import Path

import pytest

from navig_distribution import marketing, seed
from navig_distribution.store import DistributionStore

ARTICLE = """---
title: "A Title From Frontmatter"
published: false
date: 2026-10-13
tags: [agents, cli]
description: "One line."
canonical_url: ""
author_disclosure: "I work on NAVIG."
---

# A Title From Frontmatter

The first paragraph, which continues
on a second line.

## A section heading

- first bullet
- second bullet

> A quoted sentence.

```
navig status
```

Closing paragraph.
"""


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


@pytest.fixture()
def package(tmp_path):
    root = tmp_path / "launch"
    folder = root / "articles" / "01-founder-story"
    folder.mkdir(parents=True)
    (folder / "article.md").write_text(ARTICLE, encoding="utf-8")
    return root


def test_frontmatter_is_parsed_without_a_yaml_dependency():
    meta, body = marketing.parse_frontmatter(ARTICLE)
    assert meta["title"] == "A Title From Frontmatter"
    assert meta["tags"] == ["agents", "cli"]
    assert meta["published"] is False
    assert body.lstrip().startswith("# A Title")


def test_markdown_becomes_ordered_blocks():
    _meta, body = marketing.parse_frontmatter(ARTICLE)
    blocks = marketing.blocks_from_markdown(body)
    kinds = [block["kind"] for block in blocks]
    assert kinds[0] == "headline"
    assert "heading" in kinds
    assert "list" in kinds
    assert "quote" in kinds
    assert "code" in kinds
    assert kinds[-1] == "paragraph"
    # a soft-wrapped paragraph is joined, not split in two
    paragraph = next(block for block in blocks if block["text"].startswith("The first paragraph"))
    assert "continues on a second line" in paragraph["text"]


def test_import_creates_one_draft_per_article_with_its_metadata(store, package):
    result = marketing.import_package(store, package, project_id="navig")
    assert result["found"] == 1
    assert result["created"] == 1

    content = store.get_content(result["articles"][0]["content_id"])
    assert content["title"] == "A Title From Frontmatter"
    assert content["project_id"] == "navig"
    assert content["status"] == "DRAFT"
    assert content["meta"]["imported"] is True
    assert content["meta"]["disclosure"] == "I work on NAVIG."
    assert content["legacy_id"] == "launch/01-founder-story"  # keyed by the package root name
    assert len(content["blocks"]) >= 6


def test_reimporting_creates_no_duplicate(store, package):
    marketing.import_package(store, package, project_id="navig")
    second = marketing.import_package(store, package, project_id="navig")
    assert second["created"] == 0
    assert second["skipped"] == 1
    assert len([c for c in store.list_contents("navig") if c["legacy_id"]]) == 1


def test_dry_run_reports_without_writing(store, package):
    result = marketing.import_package(store, package, project_id="navig", apply=False)
    assert result["created"] == 0
    assert result["articles"][0]["would_create"] is True
    assert [c for c in store.list_contents("navig") if c["legacy_id"]] == []


def test_an_unknown_project_is_refused(store, package):
    with pytest.raises(KeyError):
        marketing.import_package(store, package, project_id="nope")


def test_imported_blocks_are_editable_one_at_a_time(store, package):
    from navig_distribution import service

    result = marketing.import_package(store, package, project_id="navig")
    content_id = result["articles"][0]["content_id"]
    doc = store.get_content(content_id)
    target = next(block for block in doc["blocks"] if block["kind"] == "paragraph")
    updated = service.update_block(content_id, target["id"], text="Rewritten paragraph.", store=store)

    assert [b["text"] for b in updated["blocks"] if b["id"] != target["id"]] == [
        b["text"] for b in doc["blocks"] if b["id"] != target["id"]
    ]
    assert updated["version"] == 2


# ── wiring: campaign attachment + platform adaptations + the real package ────


def test_a_campaign_is_created_once_and_every_draft_attaches_to_it(store, package):
    first = marketing.import_package(store, package, project_id="navig", campaign="launch-2026")
    assert first["campaign"] == "launch-2026"
    assert first["campaign_created"] is True
    content = store.get_content(first["articles"][0]["content_id"])
    assert content["campaign_id"] == "launch-2026"

    second = marketing.import_package(store, package, project_id="navig", campaign="launch-2026")
    assert second["campaign_created"] is False
    rows = [c for c in store.list_campaigns("navig") if c["id"] == "launch-2026"]
    assert len(rows) == 1


def test_platform_adaptations_import_beside_the_article_and_stay_idempotent(store, package):
    folder = package / "articles" / "01-founder-story"
    (folder / "reddit.md").write_text(
        "# Reddit adaptation — Article 01\n\nA native discussion post, not a copy.\n",
        encoding="utf-8",
    )
    (folder / "x.md").write_text("# X adaptation — Article 01\n\nA compact post.\n", encoding="utf-8")

    result = marketing.import_package(store, package, project_id="navig", campaign="launch-2026")
    assert result["found"] == 3  # one article + two adaptations
    assert result["adaptations"] == 2

    rows = {c["legacy_id"]: c for c in store.list_contents("navig")}
    reddit = rows["launch/01-founder-story/reddit"]
    assert reddit["kind"] == "adaptation"
    assert reddit["campaign_id"] == "launch-2026"
    assert reddit["title"] == "Reddit: A Title From Frontmatter"
    reddit_full = store.get_content(reddit["id"])
    assert reddit_full["meta"]["platform"] == "Reddit"

    again = marketing.import_package(store, package, project_id="navig", campaign="launch-2026")
    assert again["created"] == 0
    assert again["skipped"] == 3


_PACKAGE_ROOT = Path(__file__).resolve().parents[3] / "marketing" / "launch-2026"


@pytest.mark.skipif(
    not (_PACKAGE_ROOT / "articles").is_dir(),
    reason="the launch-2026 package is not in this checkout",
)
def test_the_real_launch_package_imports_every_works(store):
    """The whole written campaign — articles AND adaptations — into one store."""
    result = marketing.import_package(store, _PACKAGE_ROOT, project_id="navig",
                                      campaign="launch-2026")
    kinds = [row["kind"] for row in result["articles"]]
    assert result["created"] == result["found"]
    assert result["found"] >= 60, result["found"]  # 10 articles + 5×10 adaptations
    assert kinds.count("article") >= 10
    assert kinds.count("adaptation") >= 50
    assert result["campaign"] == "launch-2026"

    legacy_ids = {c["legacy_id"] for c in store.list_contents("navig")}
    assert "launch-2026/01-founder-story" in legacy_ids
    assert "launch-2026/01-founder-story/reddit" in legacy_ids
    assert "launch-2026/10-future-of-agents/hacker-news" in legacy_ids
    # every imported row carries the campaign
    assert all(c["campaign_id"] == "launch-2026"
               for c in store.list_contents("navig") if c["legacy_id"])
