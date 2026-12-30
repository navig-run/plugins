"""Composing one slot — what would be sent, with nothing sent.

Formats come from the project, not from here: a transmission is a rendered
image (the live map and the counts are computed at send time, so they are never
stale), an episode is a built video, a text dispatch is the channel's own voice.
This module calls the workspace's renderers and returns the same payload shape
every later step reads: ``method`` / ``field`` / ``file`` / ``caption`` or
``text`` — plus ``missing`` when the media has not been built yet.
"""

from __future__ import annotations

import re

from .workspace import BroadcastWorkspace


def plain(html: str) -> str:
    """Caption HTML → one readable line (for cards, prompts and receipts)."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def values(ws: BroadcastWorkspace) -> dict:
    """Live values a template formats with; empty when the project has none."""
    return ws.values()


def compose(ws: BroadcastWorkspace, slot: dict, v: dict | None = None) -> dict:
    """What would be sent for *slot*: method, file, caption (or text)."""
    v = values(ws) if v is None else v
    kind, ref = slot["kind"], slot["ref"]

    if kind == "tx":
        bulletin = ws.module(str(ws.modules.get("bulletin")))
        publish = ws.module(str(ws.modules.get("publish")))
        data = bulletin.board()
        out = ws.state_dir / f"_send-{ref}.png"
        ws.state_dir.mkdir(parents=True, exist_ok=True)
        bulletin.render_page(ref, ws.language, "wide", data).save(out)
        head = publish.TX_POSTS[ref][ws.language]
        title, _, rest = head.partition(" — ")
        return {"method": "sendPhoto", "field": "photo", "file": out,
                "caption": f"<b>{title}</b>\n\n{rest}"}

    if kind == "ep":
        publish = ws.module(str(ws.modules.get("publish")))
        media = ws.state_dir / f"tx-{ref}.mp4"
        post = publish.POSTS[ref]
        caption = f"<b>{post['title'][ws.language]}</b>\n\n" \
                  f"{post['caption'][ws.language]}".format(**v)
        return {"method": "sendVideo", "field": "video", "file": media,
                "caption": caption, "missing": not media.exists()}

    if ref == "lore":
        lore = ws.module(str(ws.modules.get("lore")))
        text = lore.pick(slot["day"])[ws.language]
        return {"method": "sendMessage", "text": text.format(**v)}

    templates = ws.texts
    if ref not in templates:
        raise KeyError(
            f"slot {slot['id']} asks for text {ref!r}, which "
            f"{ws.path / 'channel.json'} does not declare under broadcast.texts")
    return {"method": "sendMessage", "text": templates[ref].format(**v)}


def title_of(caption_html: str) -> str:
    """The leading line of a caption, tags stripped — the post's own title."""
    first = plain(caption_html).split("\n\n", 1)[0]
    return first.strip()


def slot_caption(ws: BroadcastWorkspace, slot: dict, limit: int = 220) -> str:
    """One queued post's caption as plain text — cheap context, no live render."""
    try:
        publish = ws.module(str(ws.modules.get("publish")))
        if slot["kind"] == "ep":
            post = publish.POSTS.get(slot["ref"], {}) or {}
            title = (post.get("title", {}) or {}).get(ws.language, "")
            body = (post.get("caption", {}) or {}).get(ws.language, "")
            raw = f"{title}. {body}"
        elif slot["kind"] == "tx":
            raw = (publish.TX_POSTS.get(slot["ref"], {}) or {}).get(ws.language, "")
        else:
            raw = ws.texts.get(slot["ref"], "")
    except Exception:  # noqa: BLE001 — context for a rewrite is best-effort
        raw = ""
    raw = re.sub(r"\{[^}]*\}", "", raw)          # live values fill at send time
    return plain(raw)[:limit]


PROJECT_CONTEXT_FILES = (("CAMPAIGN.md", 1300), ("DIRECTION.md", 900), ("FACTS.md", 700))


def project_context(ws: BroadcastWorkspace, files=PROJECT_CONTEXT_FILES) -> str:
    """The canon a rewrite must stay inside, cut to a prompt-sized slice."""
    parts = []
    for name, cap in files:
        try:
            text = (ws.path / name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            parts.append(f"## {name}\n{text[:cap]}")
    return "\n\n".join(parts) or "(no project files found)"
