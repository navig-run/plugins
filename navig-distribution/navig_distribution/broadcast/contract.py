"""The post contract — identity, approval binding and versioning.

  content_id   = <content_id_prefix>:<slot id>       stable forever, the join key
  content_hash = sha256 over {titles, captions, language, hashtags, media[built only],
                 thumbs, subtitles, destinations}
                 schedule and policies are EXCLUDED — rescheduling must never
                 void an approval, and an approval must never survive a change
                 to the words or the bytes it was given for.

Media with state ``derived`` (a transmission PNG, rendered at freeze time) is
listed for the operator but excluded from the hash: its bytes are protected
separately by the frozen artifact shas checked at approval time. ``not_built``
variants are excluded too — a variant that does not exist has no identity.

Identity is declared, not derived: ``content_id_prefix``, ``project_id`` and
``campaign_id`` come from ``channel.json`` so an existing project's contracts
keep the exact ids they were approved under.

This module has NO publish functions — it can never become a second engine.
"""

from __future__ import annotations

import hashlib
import html as _html
import json
from datetime import datetime, timezone
from pathlib import Path

from .workspace import BroadcastWorkspace

#: The destination template: connect_state is what the platform actually
#: reported, publish_mode says who publishes (auto_schema = a writer publishes
#: it; manual_handoff = the operator posts from the folder). A plan never
#: invents an automatic path that does not exist. Override per workspace with
#: ``broadcast.destinations``.
DESTINATION_TEMPLATE: dict[str, dict] = {
    "telegram": dict(account="@sch8ma", publish_mode="auto_schema", connect_state="ready",
                     approval="owner_required", expiration="slot_day_end",
                     cadence="WHEN[telegram]", prefs={"parse_mode": "HTML", "hashtags": False}),
    "youtube": dict(account="@sch8ma YouTube — Shorts", publish_mode="auto_schema",
                    connect_state="ready", approval="automatic", expiration="none",
                    cadence="WHEN[youtube]", prefs={"privacy": "private", "shorts": True}),
    "tiktok": dict(account="@sch8ma on TikTok", publish_mode="manual_handoff",
                   connect_state="manual", approval="owner_required", expiration="none",
                   cadence="WHEN[tiktok]", prefs={}),
    "instagram": dict(account="Instagram — Reels/Stories", publish_mode="manual_handoff",
                      connect_state="pending_connect", approval="owner_required",
                      expiration="none", cadence="WHEN[instagram]", prefs={}),
    "vk": dict(account="VK community", publish_mode="manual_handoff", connect_state="manual",
               approval="owner_required", expiration="none", cadence="WHEN[vk]", prefs={}),
}

#: Which networks a slot feeds when the caller passes no --dests.
NETWORKS_BY_KIND = {
    "ep": ["telegram", "youtube", "tiktok", "instagram", "vk"],
    "tx": ["telegram", "instagram", "vk"],
    "text": ["telegram"],
}


def file_sha(path: Path) -> str | None:
    """Full sha256 hex of the bytes — identity-grade, not a display hash."""
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def strip_tags(text: str) -> str:
    return _html.unescape(text.replace("<b>", "").replace("</b>", ""))


def content_hash(manifest: dict) -> str:
    """The approval-binding hash. Deterministic: sort_keys, compact separators."""
    media = sorted(
        ({"role": m["role"], "sha256": m["sha256"]} for m in manifest.get("media", [])
         if m.get("state") == "built" and m.get("sha256")),
        key=lambda m: m["role"])
    thumbs = sorted(
        ({"role": t["role"], "sha256": t["sha256"]} for t in manifest.get("thumbs", [])
         if t.get("sha256")),
        key=lambda t: t["role"])
    payload = {
        "titles": manifest.get("titles", {}),
        "captions": manifest.get("captions", {}),
        "language": manifest.get("language", "en"),
        "hashtags": sorted(manifest.get("hashtags", [])),
        "media": media,
        "thumbs": thumbs,
        "subtitles": manifest.get("subtitles", []),
        "destinations": sorted(
            ({"network": d["network"], "account": d.get("account", "")}
             for d in manifest.get("destinations", [])),
            key=lambda d: d["network"]),
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ── identity ────────────────────────────────────────────────────────────────
def content_id_prefix(ws: BroadcastWorkspace) -> str:
    """The namespace every content id of this channel starts with, colon included.

    A channel that already published carries ids it must never lose — a new prefix would
    read as a second content on NAVIG's side, so the project declares its own
    (``schema:wave1:``) instead of letting the folder name decide.
    """
    prefix = str(ws.config.get("content_id_prefix") or f"{ws.project_id}:")
    return prefix if prefix.endswith(":") else prefix + ":"


def stable_content_id(ws: BroadcastWorkspace, slot_id: str) -> str:
    return f"{content_id_prefix(ws)}{slot_id}"


def weekly_content_id(ws: BroadcastWorkspace, day: str, name: str) -> str:
    return f"{content_id_prefix(ws)}weekly:{day}-{name}"


# ── destinations ────────────────────────────────────────────────────────────
def _template(ws: BroadcastWorkspace) -> dict[str, dict]:
    merged = {k: dict(v) for k, v in DESTINATION_TEMPLATE.items()}
    for net, row in (ws.config.get("destinations") or {}).items():
        if isinstance(row, dict):
            merged.setdefault(str(net), {}).update(row)
    return merged


def destinations_for(ws: BroadcastWorkspace, slot: dict,
                     override: list[str] | None = None) -> list[dict]:
    template = _template(ws)
    networks = list(override) if override is not None else \
        list(NETWORKS_BY_KIND.get(slot["kind"], ["telegram"]))
    timezone_name = str(ws.config.get("timezone") or "Europe/Paris")
    out: list[dict] = []
    for net in networks:
        t = template.get(net)
        if t is None:
            raise ValueError(f"unknown destination network: {net}")
        sch = {"at": slot["at"], "timezone": timezone_name, "kind": "once",
               "cadence_ref": t["cadence"]}
        if net == "youtube":
            # selected by the weekly dispatch, not per slot
            sch = {"timezone": timezone_name, "kind": "recurring",
                   "cadence_ref": t["cadence"]}
        out.append({
            "network": net, "account": t["account"], "publish_mode": t["publish_mode"],
            "connect_state": t["connect_state"], "schedule": sch,
            "approval_policy": t["approval"], "expiration_policy": t["expiration"],
            "publication_prefs": dict(t.get("prefs") or {}),
        })
    return out


# ── manifest ────────────────────────────────────────────────────────────────
def rel(ws: BroadcastWorkspace, path: Path) -> str:
    return ws.rel(path)


def manifest_from(ws: BroadcastWorkspace, slot: dict, composed: dict,
                  frozen_dir: Path | None = None,
                  dests: list[str] | None = None) -> dict:
    """Build the manifest from a compose()-shaped payload.

    ``frozen_dir`` = the freeze directory: media then points at the frozen copy
    (``derived`` for a transmission — rendered at freeze, excluded from the
    hash; ``built`` for a stable master such as an episode mp4 — included).
    """
    kind = slot["kind"]
    caption_html = composed.get("caption") or composed.get("text") or ""
    canonical = strip_tags(caption_html)
    titles = {ws.language: canonical.split("\n\n", 1)[0].strip()}

    hashtags: list[str] = []
    if kind == "ep":
        try:
            publish = ws.module(str(ws.modules.get("publish")))
            post = publish.POSTS.get(slot["ref"], {}) or {}
            hashtags = list((post.get("tags", {}) or {}).get(ws.language, []))
            title = (post.get("title", {}) or {}).get(ws.language)
            if title and "{" not in title:
                titles[ws.language] = title
        except Exception:  # noqa: BLE001 — tags and titles are decoration, not identity
            pass

    platforms = {"telegram": caption_html}
    tg_line = canonical + (("  " + " ".join("#" + t for t in hashtags)) if hashtags else "")
    for net in ("tiktok", "instagram", "vk"):
        platforms[net] = tg_line

    media: list[dict] = []
    if composed.get("file"):
        src = Path(composed["file"])
        target = (frozen_dir / src.name) if frozen_dir is not None else src
        media.append({"role": "primary", "path": rel(ws, target),
                      "sha256": file_sha(target) or "",
                      "state": "derived" if kind == "tx" else "built"})
    if kind == "ep":
        for net in ("youtube", "tiktok", "instagram"):
            vp = ws.out_dir / net / f"tx-{slot['ref']}.mp4"
            media.append({"role": f"variant:{net}", "path": rel(ws, vp),
                          "sha256": file_sha(vp) or "",
                          "state": "built" if vp.is_file() else "not_built"})
    elif kind == "tx":
        for net in ("instagram", "vk"):
            folder = "instagram/stories" if net == "instagram" else "vk/stories"
            vp = ws.out_dir / folder / f"transmission-{slot['ref']}-story.png"
            media.append({"role": f"variant:{net}", "path": rel(ws, vp),
                          "sha256": file_sha(vp) or "",
                          "state": "built" if vp.is_file() else "not_built"})

    destinations = destinations_for(ws, slot, dests)
    auto = {d["network"]: platforms.get(d["network"], canonical)
            for d in destinations if d["publish_mode"] == "auto_schema"}
    manifest = {
        "project_id": ws.project_id,
        "campaign_id": ws.campaign_id,
        "transmission_id": (f"tx-{slot['ref']}" if kind == "tx"
                            else f"ep-{slot['ref']}" if kind == "ep"
                            else f"text-{slot['ref']}"),
        "content_id": stable_content_id(ws, slot["id"]),
        "version": 1,
        "titles": titles,
        "captions": {"canonical": canonical, "platforms": auto},
        "language": ws.language,
        "hashtags": hashtags,
        "media": media,
        "thumbs": [],
        "subtitles": [],
        "destinations": destinations,
        "campaign_metadata": {
            "batch": str(ws.config.get("batch") or "wave1"),
            "phase_gate": str(ws.config.get("phase_gate") or "phase1_mystery_only"),
            "source_slot": slot["id"], "builder": "navig distribution broadcast",
        },
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    manifest["content_hash"] = content_hash(manifest)
    required = any(d["approval_policy"] == "owner_required" for d in destinations)
    manifest["approval"] = {"required": required, "state": "pending",
                            "bound_hash": manifest["content_hash"]}
    return manifest


def build(ws: BroadcastWorkspace, slot: dict, dests: list[str] | None = None,
          composed: dict | None = None, frozen_dir: Path | None = None) -> dict:
    """Fresh-compose path. Refuses to invent identity for unbuilt media."""
    if composed is None:
        from .compose import compose, values

        composed = compose(ws, slot, values(ws))
        if composed.get("missing"):
            raise FileNotFoundError(
                f"{Path(composed['file']).name} not built yet (build the episode first)")
    return manifest_from(ws, slot, composed, frozen_dir=frozen_dir, dests=dests)


def from_frozen(ws: BroadcastWorkspace, current: dict) -> dict:
    """Identity from an already-frozen pending — never re-renders."""
    slot = current["slot"]
    composed = {"method": current["method"]}
    if current["method"] == "sendMessage":
        composed["text"] = current.get("text", "")
    else:
        composed["file"] = current["file"]
        composed["field"] = current.get("field", "photo")
        composed["caption"] = current.get("caption", "")
    frozen_dir = Path(current["file"]).parent if current.get("file") else None
    return manifest_from(ws, slot, composed, frozen_dir=frozen_dir)


def weekly_identity(ws: BroadcastWorkspace, path: Path, title: str, desc: str,
                    tags: str, day: str, name: str) -> dict:
    """Identity for the weekly video dispatch (receipt-grade; no contract file)."""
    hashtags = [t.strip() for t in tags.split(",") if t.strip()]
    manifest = {
        "titles": {ws.language: title},
        "captions": {"canonical": desc,
                     "platforms": {"youtube": f"{title}\n\n{desc}"}},
        "language": ws.language,
        "hashtags": hashtags,
        "media": [{"role": "primary", "path": rel(ws, path),
                   "sha256": file_sha(path) or "", "state": "built"}],
        "thumbs": [], "subtitles": [],
        "destinations": [{"network": "youtube",
                          "account": _template(ws)["youtube"]["account"]}],
    }
    return {"content_id": weekly_content_id(ws, day, name),
            "content_hash": content_hash(manifest), "version": 1}


# ── validate / persistence ─────────────────────────────────────────────────
def validate(ws: BroadcastWorkspace, manifest: dict) -> list[str]:
    """Everything wrong with this contract, in the order an operator cares."""
    errors: list[str] = []
    canon = manifest["captions"]["canonical"].lower()
    for token in ws.banned_tokens:
        if token in canon:
            errors.append(f"phase-1 gate: caption contains {token!r} "
                          "(no links, no signup)")
    if not canon.strip():
        errors.append("caption is empty")
    for dest in manifest["destinations"]:
        if "publish_mode" not in dest:
            errors.append(f"destination {dest.get('network')} missing publish_mode")
        sch = dest.get("schedule") or {}
        if "timezone" not in sch and sch.get("kind") != "recurring":
            errors.append(f"destination {dest.get('network')} schedule missing timezone")
        if dest.get("publish_mode") == "auto_schema" and \
                not manifest["captions"]["platforms"].get(dest["network"]):
            errors.append(f"auto destination {dest['network']} has no platform caption")
    for entry in manifest["media"]:
        if entry["state"] == "built":
            path = Path(entry["path"])
            if not path.is_absolute():
                path = ws.path / path
            if not path.is_file():
                errors.append(f"media marked built but missing: {entry['path']}")
    return errors


def contract_path(ws: BroadcastWorkspace, content_id: str) -> Path:
    return ws.contracts_dir / (content_id.replace(":", "-") + ".json")


def write_contract(ws: BroadcastWorkspace, manifest: dict) -> tuple[Path, int]:
    """Create or version the contract file. Returns (path, version).

    An unchanged hash keeps the version AND the approval; a changed hash bumps
    the version and resets the approval to pending, because the operator has
    not seen the new words or bytes yet.
    """
    ws.contracts_dir.mkdir(parents=True, exist_ok=True)
    path = contract_path(ws, manifest["content_id"])
    if path.is_file():
        old = json.loads(path.read_text(encoding="utf-8"))
        if old.get("content_hash") == manifest["content_hash"]:
            manifest["version"] = int(old.get("current_version", old.get("version", 1)))
            manifest["versions"] = old.get("versions") or []
            manifest["current_version"] = manifest["version"]
            manifest["approval"] = old.get("approval") or manifest.get("approval")
            manifest.setdefault("created_at", old.get("created_at"))
        else:
            version = int(old.get("current_version", old.get("version", 1))) + 1
            manifest["version"] = version
            manifest["versions"] = list(old.get("versions") or []) + [{
                "version": version, "content_hash": manifest["content_hash"],
                "created_at": datetime.now(timezone.utc).isoformat(),
                "reason": "content changed"}]
            manifest["current_version"] = version
            manifest["approval"] = {
                "required": (old.get("approval") or {}).get("required", True),
                "state": "pending", "bound_hash": manifest["content_hash"]}
            manifest.setdefault("created_at", old.get("created_at"))
    else:
        manifest["version"] = 1
        manifest["versions"] = [{"version": 1,
                                 "content_hash": manifest["content_hash"],
                                 "created_at": manifest["created_at"],
                                 "reason": "created"}]
        manifest["current_version"] = 1
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return path, int(manifest["current_version"])


def mark_approved(ws: BroadcastWorkspace, content_id: str) -> None:
    """After a real send: record what was approved (state only — not hashed)."""
    path = contract_path(ws, content_id)
    if not path.is_file():
        return
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest.setdefault("approval", {})["state"] = "approved"
    manifest["approval"]["decided_at"] = datetime.now(timezone.utc).isoformat()
    manifest["approval"]["bound_hash"] = manifest.get("content_hash")
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")


def read_contract(ws: BroadcastWorkspace, content_id: str) -> dict | None:
    path = contract_path(ws, content_id)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
