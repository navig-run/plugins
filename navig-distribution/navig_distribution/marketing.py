"""Import a written content package as drafts.

The NAVIG launch package (`marketing/launch-2026/`) is ten articles with
frontmatter, QA'd prose and a per-platform adaptation beside each one. It is
exactly what a distribution desk needs, and it must not be retyped.

The import is conservative:

* the article's own frontmatter is the source of title, date, tags, canonical
  URL and the author disclosure;
* the markdown body becomes ordered blocks so each paragraph is editable on its
  own, which is the whole point of the Studio;
* the folder path is the identity, keyed by the package root's own name
  (`<package>/<folder>`), so re-importing updates nothing, creates no
  duplicate, and two different packages can never collide;
* the five per-platform adaptations beside each article import too, as
  ``kind="adaptation"`` documents keyed ``<package>/<folder>/<platform>``;
* ``campaign=`` attaches every created document to a project-scoped campaign,
  creating the campaign row once if the project does not have it yet;
* nothing is published, nothing is linted away — imported copy is marked
  ``imported`` and keeps its source path.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import content as content_mod
from .store import DistributionStore, utcnow

FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
KEY_VALUE_RE = re.compile(r"^([a-zA-Z_][\w-]*):\s*(.*)$")
BULLET_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
FENCE_RE = re.compile(r"^\s*```")

#: Platform adaptations that live beside every ``article.md`` (stem → label).
ADAPTATIONS: dict[str, str] = {
    "daily-dev": "daily.dev",
    "reddit": "Reddit",
    "hacker-news": "Hacker News",
    "linkedin": "LinkedIn",
    "x": "X",
}


def _ensure_campaign(store: DistributionStore, project_id: str, campaign: str,
                     *, apply: bool = True) -> tuple[str, bool]:
    """Return ``(campaign_id, created)`` — creating the row once when missing."""
    existing = store.get_campaign(campaign)
    if existing:
        return str(existing["id"]), False
    if not apply:
        return campaign, False
    store.save_campaign({
        "id": campaign,
        "project_id": project_id,
        "name": campaign.replace("-", " "),
        "objective": "Publish the imported written package on the channels that fit it.",
        "status": "proposal",
        "thesis": f"Created by `navig distribution content import --campaign {campaign}`.",
    })
    return campaign, True


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse the small YAML subset these packages use. No dependency, no surprise."""
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    meta: dict[str, Any] = {}
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        hit = KEY_VALUE_RE.match(line.strip())
        if not hit:
            continue
        key, raw = hit.group(1), hit.group(2).strip()
        raw = re.sub(r"\s+#.*$", "", raw).strip()
        if raw.startswith("[") and raw.endswith("]"):
            meta[key] = [item.strip().strip("'\"") for item in raw[1:-1].split(",") if item.strip()]
        elif raw.startswith(('"', "'")) and raw.endswith(('"', "'")) and len(raw) >= 2:
            meta[key] = raw[1:-1]
        elif raw.lower() in {"true", "false"}:
            meta[key] = raw.lower() == "true"
        else:
            meta[key] = raw
    return meta, text[match.end():]


def blocks_from_markdown(body: str) -> list[dict[str, Any]]:
    """Markdown → ordered blocks. Headings, paragraphs, lists, quotes and code."""
    blocks: list[dict[str, Any]] = []
    paragraph: list[str] = []
    bullets: list[str] = []
    quote: list[str] = []
    fence: list[str] | None = None

    def flush() -> None:
        nonlocal paragraph, bullets, quote
        if paragraph:
            blocks.append(content_mod.make_block("paragraph", " ".join(paragraph).strip()))
            paragraph = []
        if bullets:
            blocks.append(content_mod.make_block("list", "\n".join(bullets).strip()))
            bullets = []
        if quote:
            blocks.append(content_mod.make_block("quote", " ".join(quote).strip()))
            quote = []

    for line in (body or "").splitlines():
        if fence is not None:
            if FENCE_RE.match(line):
                blocks.append(content_mod.make_block("code", "\n".join(fence).strip()))
                fence = None
            else:
                fence.append(line)
            continue
        if FENCE_RE.match(line):
            flush()
            fence = []
            continue
        heading = HEADING_RE.match(line)
        if heading:
            flush()
            level, text = len(heading.group(1)), heading.group(2).strip()
            blocks.append(content_mod.make_block("heading" if level >= 2 else "headline", text))
            continue
        bullet = BULLET_RE.match(line)
        if bullet:
            if paragraph or quote:
                flush()
            bullets.append(f"- {bullet.group(1).strip()}")
            continue
        if line.lstrip().startswith("> "):
            if paragraph or bullets:
                flush()
            quote.append(line.lstrip()[2:].strip())
            continue
        if not line.strip():
            flush()
            continue
        if bullets or quote:
            flush()
        paragraph.append(line.strip())
    if fence is not None and fence:
        blocks.append(content_mod.make_block("code", "\n".join(fence).strip()))
    flush()
    return [block for block in blocks if block["text"].strip()]


def _folder_meta(folder: Path) -> dict[str, Any]:
    return {"slug": folder.name, "number": folder.name.split("-", 1)[0] if "-" in folder.name else ""}


def import_article(store: DistributionStore, path: Path, *, project_id: str = "navig",
                   apply: bool = True, campaign_id: str | None = None,
                   kind: str = "article", platform: str | None = None,
                   fallback_title: str = "",
                   legacy_prefix: str = "launch-2026",
                   imported_from: str = "marketing/launch-2026") -> dict[str, Any]:
    """Import one ``article.md`` (or a platform adaptation); idempotent on its legacy id."""
    text = path.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    blocks = blocks_from_markdown(body)
    folder = path.parent
    legacy_id = (f"{legacy_prefix}/{folder.name}/{path.stem}" if platform
                 else f"{legacy_prefix}/{folder.name}")
    if platform:
        title = f"{platform}: {fallback_title or folder.name}"
    else:
        title = str(meta.get("title") or (blocks[0]["text"] if blocks else folder.name))
    doc_meta = {
        "canonical_url": meta.get("canonical_url") or None,
        "tags": meta.get("tags") or [],
        "published": meta.get("published", False),
        "date": meta.get("date"),
        "description": meta.get("description"),
        "disclosure": meta.get("author_disclosure"),
        "source_path": str(path).replace("\\", "/"),
        "imported": True,
        "imported_from": imported_from,
        "folder": folder.name,
        **({"platform": platform} if platform else {}),
    }
    existing = store.find_content_by_legacy(legacy_id)
    if existing:
        full = store.get_content(existing["id"]) or {}
        return {"slug": folder.name, "content_id": existing["id"], "created": False,
                "blocks": len(full.get("blocks") or []), "title": existing["title"],
                "kind": kind}
    if not apply:
        return {"slug": folder.name, "content_id": None, "created": False, "would_create": True,
                "blocks": len(blocks), "title": title, "kind": kind}
    doc = {
        "id": f"cnt_{legacy_id.replace('/', '_').replace('-', '_')}",
        "project_id": project_id,
        "campaign_id": campaign_id,
        "channel_id": None,
        "title": title,
        "kind": kind,
        "locale": str(meta.get("language") or "en"),
        "status": "DRAFT",
        "blocks": blocks,
        "meta": doc_meta,
        "content_hash": content_mod.content_hash(title, blocks, doc_meta),
        "legacy_id": legacy_id,
        "version": 1,
        "created_at": utcnow(),
    }
    store.save_content(doc, author="import:marketing/launch-2026", reason=f"import {legacy_id}")
    return {"slug": folder.name, "content_id": doc["id"], "created": True,
            "blocks": len(blocks), "title": title, "kind": kind}


def import_package(store: DistributionStore, root: Path | str, *, project_id: str = "navig",
                   apply: bool = True, campaign: str | None = None) -> dict[str, Any]:
    """Import every ``*/article.md`` (and its platform adaptations) under a package root."""
    base = Path(root)
    articles_dir = base / "articles" if (base / "articles").is_dir() else base
    if not articles_dir.is_dir():
        raise FileNotFoundError(f"no article package at {articles_dir}")
    project = store.get_project(project_id)
    if not project:
        raise KeyError(f"project not found: {project_id}")

    campaign_id: str | None = None
    campaign_created = False
    if campaign:
        campaign_id, campaign_created = _ensure_campaign(
            store, project_id, campaign, apply=apply)

    # The package root's own name namespaces every id: two different packages
    # can never collide, and this launch package still keys exactly as before.
    legacy_prefix = base.name
    package_path = str(base).replace("\\", "/")

    results = [import_article(store, path, project_id=project_id, apply=apply,
                              campaign_id=campaign_id, legacy_prefix=legacy_prefix,
                              imported_from=package_path)
               for path in sorted(articles_dir.glob("*/article.md"))]
    article_titles = {row["slug"]: row["title"] for row in results}
    for folder in sorted(p for p in articles_dir.iterdir() if p.is_dir()):
        for stem, label in ADAPTATIONS.items():
            adaptation = folder / f"{stem}.md"
            if not adaptation.is_file():
                continue
            results.append(import_article(
                store, adaptation, project_id=project_id, apply=apply,
                campaign_id=campaign_id, kind="adaptation", platform=label,
                fallback_title=article_titles.get(folder.name, ""),
                legacy_prefix=legacy_prefix, imported_from=package_path))
    created = [row for row in results if row["created"]]
    return {
        "project_id": project_id,
        "root": str(base),
        "found": len(results),
        "created": len(created),
        "skipped": len(results) - len(created),
        "blocks": sum(row.get("blocks") or 0 for row in created),
        "articles": results,
        "adaptations": sum(1 for row in results if row["kind"] == "adaptation"),
        "campaign": campaign_id,
        "campaign_created": campaign_created,
        "apply": apply,
    }
