"""Content documents — the block model, hashing, versioning and AI edits.

A document is an ordered list of blocks::

    {"id": "b7", "kind": "paragraph", "text": "…", "meta": {}}

The rules that make the editor trustworthy:

* **One block, one edit.** Every operation addresses a single block id and
  returns the new document — nothing else is rewritten, so regenerating a
  paragraph can never quietly rewrite the article.
* **Every edit is a version.** ``service.update_content`` writes the previous
  state to ``content_versions`` before the new one lands (see ``store.save_content``).
* **The hash is the contract.** ``content_hash`` covers title + blocks + the
  platform-facing meta, canonically serialised, so an approval bound to a hash
  is invalidated by a one-character change anywhere in the payload.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any, Iterable

BLOCK_KINDS = (
    "headline",
    "subtitle",
    "heading",
    "intro",
    "paragraph",
    "quote",
    "list",
    "code",
    "media",
    "cta",
    "link",
    "tags",
)

#: Kinds whose payload is free text the AI may rewrite.
TEXT_KINDS = {"headline", "subtitle", "heading", "intro", "paragraph", "quote", "cta"}

#: Meta keys that are part of what the destination will receive.
HASHED_META_KEYS = ("title", "tags", "canonical_url", "language", "target", "subreddit",
                    "flair", "category", "summary")


def new_id(prefix: str = "b") -> str:
    return f"{prefix}{uuid.uuid4().hex[:10]}"


def make_block(kind: str, text: str = "", **meta: Any) -> dict[str, Any]:
    if kind not in BLOCK_KINDS:
        raise ValueError(f"unknown block kind: {kind}")
    return {"id": new_id(), "kind": kind, "text": text, "meta": meta}


def normalise_blocks(blocks: Iterable[Any]) -> list[dict[str, Any]]:
    """Coerce loose input into well-formed blocks (ids assigned when missing)."""
    out: list[dict[str, Any]] = []
    for raw in blocks or []:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "paragraph")
        if kind not in BLOCK_KINDS:
            kind = "paragraph"
        out.append({
            "id": str(raw.get("id") or new_id()),
            "kind": kind,
            "text": str(raw.get("text") or ""),
            "meta": dict(raw.get("meta") or {}),
        })
    return out


def find_block(blocks: list[dict[str, Any]], block_id: str) -> tuple[int, dict[str, Any]]:
    for index, block in enumerate(blocks):
        if block.get("id") == block_id:
            return index, block
    raise KeyError(f"block not found: {block_id}")


def replace_block(blocks: list[dict[str, Any]], block_id: str,
                  text: str | None = None, meta: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return a NEW block list with exactly one block changed."""
    index, block = find_block(blocks, block_id)
    updated = list(blocks)
    updated[index] = {
        **block,
        "text": block.get("text", "") if text is None else text,
        "meta": {**block.get("meta", {}), **(meta or {})},
    }
    return updated


def insert_block(blocks: list[dict[str, Any]], block: dict[str, Any],
                 after: str | None = None) -> list[dict[str, Any]]:
    updated = list(blocks)
    if after:
        index, _ = find_block(blocks, after)
        updated.insert(index + 1, block)
    else:
        updated.append(block)
    return updated


def delete_block(blocks: list[dict[str, Any]], block_id: str) -> list[dict[str, Any]]:
    find_block(blocks, block_id)  # raises KeyError when absent
    return [b for b in blocks if b.get("id") != block_id]


def move_block(blocks: list[dict[str, Any]], block_id: str, direction: int) -> list[dict[str, Any]]:
    index, _ = find_block(blocks, block_id)
    target = index + (1 if direction > 0 else -1)
    if target < 0 or target >= len(blocks):
        return list(blocks)
    updated = list(blocks)
    updated[index], updated[target] = updated[target], updated[index]
    return updated


def plain_text(blocks: list[dict[str, Any]]) -> str:
    """Render blocks to plain text — used for gates, previews and quality checks."""
    parts: list[str] = []
    for block in blocks:
        kind = block.get("kind")
        text = str(block.get("text") or "")
        if kind == "list":
            parts.extend(f"- {line}" for line in text.splitlines() if line.strip())
        elif kind == "code":
            parts.append(f"```\n{text}\n```")
        elif kind == "media":
            parts.append(f"[media: {block.get('meta', {}).get('alt') or text or 'asset'}]")
        elif text:
            parts.append(text)
    return "\n\n".join(parts).strip()


def content_hash(title: str, blocks: list[dict[str, Any]], meta: dict[str, Any]) -> str:
    """Stable sha256 over everything the destination will actually receive.

    ``meta`` is filtered to the destination-facing keys so adding an internal
    field (an editor note, a score) does not invalidate an approval — but any
    change to what a reader will see does.
    """
    payload = {
        "title": title or "",
        "blocks": [
            {"kind": b.get("kind"), "text": b.get("text") or "",
             "meta": {k: v for k, v in (b.get("meta") or {}).items() if v not in (None, "", [])}}
            for b in blocks
        ],
        "meta": {k: meta.get(k) for k in HASHED_META_KEYS if meta.get(k) not in (None, "", [])},
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def assets_hash(assets: list[dict[str, Any]] | None) -> str:
    """Hash of the asset set an approval binds to (path + role, not bytes)."""
    items = sorted(
        ({"path": str(a.get("path") or ""), "role": str(a.get("role") or "")} for a in assets or []),
        key=lambda a: (a["path"], a["role"]),
    )
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode("utf-8")).hexdigest()


# ── block-level comparison (version restore + "what changed") ────────────────

def block_diff(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> dict[str, list[str]]:
    old_by_id = {b["id"]: b for b in old if isinstance(b, dict) and b.get("id")}
    new_by_id = {b["id"]: b for b in new if isinstance(b, dict) and b.get("id")}
    added = [i for i in new_by_id if i not in old_by_id]
    removed = [i for i in old_by_id if i not in new_by_id]
    changed = [
        i for i in new_by_id
        if i in old_by_id and (old_by_id[i].get("text") != new_by_id[i].get("text")
                               or old_by_id[i].get("kind") != new_by_id[i].get("kind"))
    ]
    return {"added": added, "removed": removed, "changed": changed}


# ── deterministic quality checks (no model needed) ──────────────────────────

#: Marketing language that makes copy read as an advert.
FILLER_PHRASES = (
    "revolutionary", "game-changing", "game changing", "world's first", "worlds first",
    "seamless", "unleash", "cutting-edge", "cutting edge", "next-generation",
    "state of the art", "best-in-class", "best in class", "10x", "supercharge",
    "paradigm shift", "disrupt", "synergy", "leverage",
)

#: Claims that must be backed by a project's recorded evidence.
UNVERIFIABLE_CLAIM_RE = re.compile(
    r"\b(\d[\d,.]*\s*(?:%|percent|users|players|citizens|members|downloads|stars))\b",
    re.IGNORECASE,
)

SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"\b(?:api[_-]?key|secret|password|token)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{12,}",
               re.IGNORECASE),
)

URL_RE = re.compile(r"https?://[^\s<>\)\]]+", re.IGNORECASE)


def lint_text(text: str) -> dict[str, list[str]]:
    """Return ``{issue_kind: [matches]}`` for the deterministic copy checks."""
    lowered = text.lower()
    filler = sorted({p for p in FILLER_PHRASES if p in lowered})
    claims = sorted(set(m.group(0) for m in UNVERIFIABLE_CLAIM_RE.finditer(text)))
    secrets = [m.group(0)[:4] + "…" for pattern in SECRET_PATTERNS for m in pattern.finditer(text)]
    urls = sorted(set(URL_RE.findall(text)))
    return {"filler": filler, "claims": claims, "secrets": secrets, "urls": urls}


def redact(text: str) -> str:
    """Mask anything that looks like a credential before it reaches a log or a receipt."""
    out = text
    for pattern in SECRET_PATTERNS:
        out = pattern.sub("[redacted]", out)
    return out


# ── AI editing ───────────────────────────────────────────────────────────────

ACTIONS: dict[str, str] = {
    "rewrite": "Rewrite this so it reads as if a careful human wrote it. Keep every fact.",
    "shorten": "Shorten this by about a third without losing a fact.",
    "expand": "Expand this with one concrete, verifiable detail. Never invent numbers.",
    "technical": "Make this more technical and specific. Name the mechanism.",
    "mysterious": "Make this more evocative and restrained. Imply more, explain less, invent nothing.",
    "playful": "Make this more playful without becoming jokey or salesy.",
    "direct": "Make this blunt and direct. Cut every hedge.",
    "no-marketing": "Remove marketing language. State what it is and what it does.",
    "clarity": "Improve clarity: shorter sentences, one idea each.",
    "localize": "Localise this for the target language and culture. Keep product names unchanged.",
    "three-alternatives": "Produce three distinct alternative versions of this passage.",
    "fact-check": "List any claim you cannot verify from the project brief. Do not rewrite the passage.",
}


def build_edit_messages(
    *,
    action: str,
    text: str,
    instruction: str = "",
    project: dict[str, Any] | None = None,
    identity: dict[str, Any] | None = None,
    destination: dict[str, Any] | None = None,
    locale: str = "en",
) -> list[dict[str, str]]:
    """Build the prompt for a single-block edit.

    The system prompt carries the project's verified facts and canon so the
    model writes from the brief, not from its priors; the user prompt carries
    ONLY the selected block, which is what keeps a regeneration local.
    """
    project = project or {}
    canon = project.get("canon") or {}
    voice = (identity or {}).get("voice") or project.get("voice") or {}

    facts = "\n".join(f"- {c}" for c in (project.get("claims") or [])) or "- (none recorded)"
    forbidden = ", ".join(canon.get("confidential") or []) or "(none)"
    confusable = canon.get("confusable_pairs") or []
    pairs = "\n".join(f"- {p.get('wrong')} must never be used for {p.get('right')}"
                      for p in confusable if isinstance(p, dict)) or "- (none)"
    tone = ", ".join(f"{k}={v}" for k, v in voice.items() if v) or "(unspecified)"

    system = (
        f"You are editing one block of a publication for {project.get('name') or 'the project'}.\n"
        f"Product category: {project.get('category') or 'unknown'}.\n"
        f"Verified capabilities (the ONLY things you may assert):\n{facts}\n"
        f"Confidential — never mention: {forbidden}\n"
        f"Vocabulary rules:\n{pairs}\n"
        f"Voice: {tone}\n"
        f"Write in: {locale}\n"
        "Return ONLY the replacement text for the block. No preamble, no quotes around it, "
        "no explanation. Invent no testimonials, users, numbers, partnerships or features."
    )
    instruction_text = instruction.strip() or ACTIONS.get(action, ACTIONS["rewrite"])
    destination_text = ""
    if destination:
        destination_text = (
            f"\nDestination: {destination.get('name')} ({destination.get('platform')}); "
            f"format expected: {destination.get('content_format') or 'unspecified'}; "
            f"self-promotion policy: {destination.get('self_promo_policy') or 'not stated'}."
        )
    user = (
        f"Task: {instruction_text}{destination_text}\n\n"
        f"Block to replace (rewrite only this):\n{text}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def split_alternatives(output: str) -> list[str]:
    """Split a ``three-alternatives`` reply into up to three clean options."""
    text = (output or "").strip()
    if not text:
        return []
    parts = re.split(r"(?m)^\s*(?:[1-3][.)]|Option\s*[1-3]\s*[:.-]|—{2,})\s*", text)
    options = [p.strip() for p in parts if p.strip()]
    if len(options) <= 1:
        options = [p.strip() for p in text.split("\n\n") if p.strip()]
    return options[:3]
