"""Freeze · review · approve · skip — the operator's half of a broadcast.

The rule the whole module exists to enforce: **a human approves bytes, not an
intention**. ``freeze`` writes the exact artifact that will ship (media copy,
caption file, content hash, media hash) and never re-composes afterwards;
``approve`` sends that frozen artifact and refuses when anything in it moved
since the review. Every refusal is a non-zero exit with the reason printed, so
a scheduled task's log is the whole story.

Who does what: this plugin renders nothing and owns no account. Publishing goes
through NAVIG's Social Studio (``transport.py``); the review card is
``navig social card`` (another plugin's public CLI, invoked as a subprocess) with
``navig notify send`` as the fallback when the card cannot be delivered.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import compose as C
from . import contract as CT
from . import schedule as S
from . import transport as T
from .workspace import BroadcastWorkspace

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_UNSENT = 3

# why the last review card did not go out — a scheduled task's stdout is a log
# nobody reads, so a refusal has to travel with the message that does arrive
_CARD_ERROR = ""


def _note_card_error(reason: str) -> None:
    global _CARD_ERROR
    _CARD_ERROR = " ".join(str(reason).split())[:180]


@dataclass
class Outcome:
    """The result of one verb: lines to print, an exit code, optional payload."""

    code: int = EXIT_OK
    lines: list[str] = field(default_factory=list)
    payload: dict[str, Any] | None = None

    def add(self, *lines: str) -> "Outcome":
        self.lines.extend(lines)
        return self

    def render(self) -> str:
        return "\n".join(self.lines)


# ── calling NAVIG's own CLIs ────────────────────────────────────────────────


def navig_argv() -> list[str]:
    """How to invoke the ``navig`` CLI from inside a plugin command."""
    exe = shutil.which("navig")
    return [exe] if exe else [sys.executable, "-m", "navig"]


def _run(argv: list[str], timeout: float = 180.0) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


_CARD_FLAGS: dict[str, bool] | None = None


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_BOX_DRAWING = re.compile(r"[\u2500-\u257f|]")


def _plain_help(raw: str) -> str:
    """Strip colour and the table borders the CLI draws around an option list.

    Measured the hard way: with borders in place every option line starts with `│`, so a
    line-anchored search found none of the flags and the engine quietly used the small card
    even on a NAVIG that advertises the rich one.
    """
    return _BOX_DRAWING.sub(" ", _ANSI_ESCAPE.sub("", raw))


def card_capabilities() -> dict[str, bool]:
    """Which review-card options this NAVIG advertises.

    The card grew over time (``--network``, ``--edit``, ``--regenerate``, a
    queue index). Asking the CLI once keeps this plugin working on an older
    NAVIG instead of silently losing every card to a "no such option" exit 2.
    """
    global _CARD_FLAGS
    if _CARD_FLAGS is not None:
        return _CARD_FLAGS
    flags = ("--network", "--channel", "--queue-file", "--position",
             "--scheduled-at", "--edit", "--regenerate", "--content-id", "--video")
    found = dict.fromkeys(flags, False)
    try:
        r = _run([*navig_argv(), "social", "card", "--help"], timeout=60)
        text = _plain_help(f"{r.stdout}\n{r.stderr}")
        for flag in flags:
            token = re.escape(flag)
            at_line_start = re.search(rf"(?m)^\s*{token}\b", text)
            anywhere = re.search(rf"(?<![\w-]){token}(?![\w-])", text)
            found[flag] = bool(at_line_start or anywhere)
    except Exception:  # noqa: BLE001 — no help text means "assume the small card"
        pass
    _CARD_FLAGS = found
    return found


def _card_title(ws: BroadcastWorkspace, slot: dict) -> str:
    """The network label rides in the title: the card is schema-bound, the
    heading is not, so the operator can still see where the post goes even when
    the card has no network row."""
    kind = slot["kind"].upper()
    return f"{ws.title_prefix} · {ws.network_label} · {kind} {slot['ref']} · {slot['day']}"


# ── pending state ───────────────────────────────────────────────────────────


def pending(ws: BroadcastWorkspace) -> dict | None:
    """The frozen post waiting for review, if any (never raises on bad JSON)."""
    path = ws.pending_current
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def pending_dir(ws: BroadcastWorkspace, cur: dict) -> Path:
    raw = cur.get("file")
    return Path(raw).parent if raw else ws.pending_dir / cur["slot"]["id"]


def _write_current(ws: BroadcastWorkspace, cur: dict) -> None:
    ws.pending_current.write_text(json.dumps(cur, ensure_ascii=False, indent=1),
                                  encoding="utf-8")


def expire_stale(ws: BroadcastWorkspace, out: Outcome | None = None) -> None:
    """A pending post from an earlier day is over — archive it, free the slot."""
    cur = pending(ws)
    if not cur:
        return
    today = ws.now().date().isoformat()
    if cur["slot"]["day"] >= today:
        return
    slot_id = cur["slot"]["id"]
    src = ws.pending_dir / slot_id
    dst = ws.pending_dir / "expired" / slot_id
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.move(str(src), str(dst))
    ws.pending_current.unlink(missing_ok=True)
    if out is not None:
        out.add(f"  EXPIRED {slot_id} — never approved; archived (nothing sent)")
    drop_draft(ws, cur.get("content_id"), "expired", out)


def drop_draft(ws: BroadcastWorkspace, content_id: str | None, why: str,
               out: Outcome | None = None) -> None:
    """NAVIG must not keep an unpublished draft we abandoned (best effort)."""
    if not content_id:
        return
    try:
        res = T.drop(ws, content_id)
    except Exception as exc:  # noqa: BLE001 — cleanup never blocks the operator
        if out is not None:
            out.add(f"  ! navig drop failed ({exc}) — stale draft may remain ({why})")
        return
    if res.get("degraded") and out is not None:
        out.add(f"  ! navig drop degraded ({res['degraded']}) — "
                f"a stale draft remains in NAVIG ({why})")


def attach_identity(ws: BroadcastWorkspace, cur: dict, out: Outcome | None = None) -> None:
    """content_id / hash / version / frozen shas — identity must never block a freeze."""
    try:
        manifest = CT.from_frozen(ws, cur)
        _, version = CT.write_contract(ws, manifest)
    except Exception as exc:  # noqa: BLE001 — a contract bug must not lose a frozen post
        if out is not None:
            out.add(f"  ! identity attach failed ({exc}) — pending kept; adopt later")
        return
    caption = cur.get("caption") or cur.get("text") or ""
    cur["content_id"] = manifest["content_id"]
    cur["content_hash"] = manifest["content_hash"]
    cur["version"] = version
    frozen = {"caption_sha256": hashlib.sha256(caption.encode("utf-8")).hexdigest()}
    if cur.get("method") != "sendMessage" and cur.get("file"):
        digest = CT.file_sha(Path(cur["file"]))
        if digest:
            frozen["media_sha256"] = digest
    cur["frozen"] = frozen
    _write_current(ws, cur)


def adopt_identity(ws: BroadcastWorkspace) -> None:
    """Give a legacy pending its content id — without re-rendering or sending."""
    cur = pending(ws)
    if not cur or cur.get("content_id"):
        return
    attach_identity(ws, cur)


# ── freeze (freeze → submit → notify) ───────────────────────────────────────


def freeze(ws: BroadcastWorkspace, slot: dict) -> Outcome:
    """Freeze today's composed post for approval — nothing leaves this machine."""
    out = Outcome()
    expire_stale(ws, out)
    cur = pending(ws)
    if cur:
        return out.add(f"  pending already waiting: {cur['slot']['id']} "
                       f"(approve with `navig distribution broadcast approve`)")
    composed = C.compose(ws, slot)
    if composed.get("missing"):
        return out.add(f"  SKIP {slot['id']}: {Path(composed['file']).name} not built yet")
    directory = ws.pending_dir / slot["id"]
    directory.mkdir(parents=True, exist_ok=True)
    frozen: dict[str, Any] = {
        "slot": slot,
        "method": composed["method"],
        "created": datetime.now(timezone.utc).isoformat(),
    }
    if composed["method"] == "sendMessage":
        frozen["text"] = composed["text"]
        (directory / "caption.txt").write_text(composed["text"], encoding="utf-8")
    else:
        media = directory / Path(composed["file"]).name
        shutil.copyfile(composed["file"], media)
        frozen["file"] = str(media)
        frozen["field"] = composed["field"]
        frozen["caption"] = composed["caption"]
        (directory / "caption.txt").write_text(composed["caption"], encoding="utf-8")
    _write_current(ws, frozen)
    attach_identity(ws, frozen, out)
    # submit FIRST, so the review card can bind NAVIG's own post id
    submit(ws, frozen, out)
    notify(ws, frozen, directory, out)
    return out.add(f"  PENDING {slot['id']} — waiting for review → {directory}")


def submit(ws: BroadcastWorkspace, cur: dict, out: Outcome) -> None:
    """Best-effort Studio draft of the frozen artifact.

    Never blocks the freeze: a degraded NAVIG means this post has no Studio
    row, and the operator finds out at approve time with nothing sent.
    """
    try:
        res = T.submit(ws, cur)
    except Exception as exc:  # noqa: BLE001 — notification-class, never fatal
        out.add(f"  ! navig submit failed ({exc}) — post is frozen, approval will retry")
        return
    if res.get("degraded"):
        out.add(f"  ! navig submit degraded ({res['degraded']})")
        return
    if res.get("post_id") is not None:
        cur["navig_post_id"] = res["post_id"]
        _write_current(ws, cur)
    out.add(f"  navig: {res.get('acceptance') or 'ok'} (post {res.get('post_id')})")
    for warning in res.get("warnings") or []:
        out.add(f"  ! navig warning: {warning}")


def card_payload(ws: BroadcastWorkspace, cur: dict) -> dict[str, Any]:
    """The JSON a card's edit/regenerate hook prints (NAVIG's own contract)."""
    slot = cur["slot"]
    path, position = S.write_queue_index(ws, slot["id"])
    approve_cmd = [*navig_argv(), "distribution", "broadcast", "approve",
                   "--workspace", str(ws.path)]
    if cur.get("content_hash"):
        approve_cmd += ["--expect-hash", cur["content_hash"]]
    media = None
    if cur.get("file") and Path(cur["file"]).is_file():
        media_path = Path(cur["file"])
        media = {"kind": "video" if cur.get("field") == "video" else "photo",
                 "name": media_path.name, "bytes": media_path.stat().st_size,
                 "path": str(media_path)}
    return {
        "title": _card_title(ws, slot),
        "preview_html": cur.get("caption") or cur.get("text") or "",
        "content_hash": cur.get("content_hash"),
        "content_id": cur.get("content_id"),
        "post_id": cur.get("navig_post_id"),
        "media": media,
        "approve_argv": approve_cmd,
        "queue": S.queue_index(ws, slot["id"]),
        "position": position,
        "scheduled_at": slot.get("at"),
        "destination": ws.channel,
        "destination_url": ws.channel_url,
        "networks": [ws.network_label],
        "queue_file": str(path),
    }


def notify(ws: BroadcastWorkspace, cur: dict, directory: Path, out: Outcome) -> None:
    """Ask the operator to review today's post — on the phone, with the post."""
    if send_card(ws, cur, out):
        return
    slot = cur["slot"]
    caption = (cur.get("caption") or cur.get("text") or "")
    caption = caption.replace("<b>", "").replace("</b>", "")
    body = (
        f"POST  {ws.network_label} · {slot['kind'].upper()} {slot['ref']} · day {slot['day']}\n"
        f"STATUS  waiting for your review\n"
        f"CAPTION  {caption}\n"
        f"REVIEW  {directory} (media + caption.txt)\n"
        f"APPROVE  navig distribution broadcast approve --workspace {ws.path}\n"
        f"SKIP  navig distribution broadcast skip --workspace {ws.path}"
    )
    if _CARD_ERROR:
        body += f"\nNOTE  the review card was refused ({_CARD_ERROR})"
    title = f"{ws.title_prefix} — today's post is waiting"
    try:
        _run([*navig_argv(), "notify", "send", "approval", title, "-b", body], timeout=60)
    except Exception as exc:  # noqa: BLE001 — the pending post IS the state
        out.add(f"  ! notify failed ({exc}) — pending post is in {directory}")


def send_card(ws: BroadcastWorkspace, cur: dict, out: Outcome | None = None) -> bool:
    """`navig social card` for the frozen post → True when Telegram took it."""
    slot = cur["slot"]
    caps = card_capabilities()
    queue_file, position = S.write_queue_index(ws, slot["id"])
    approve_cmd = [*navig_argv(), "distribution", "broadcast", "approve",
                   "--workspace", str(ws.path)]
    if cur.get("content_hash"):
        approve_cmd += ["--expect-hash", cur["content_hash"]]
    skip_cmd = [*navig_argv(), "distribution", "broadcast", "skip",
                "--workspace", str(ws.path)]
    argv = [*navig_argv(), "social", "card", "--title", _card_title(ws, slot),
            "--approve", json.dumps(approve_cmd), "--skip", json.dumps(skip_cmd),
            "--cwd", str(ws.path),
            "--caption", cur.get("caption") or cur.get("text") or "",
            "--ttl-hours", "26", "--json"]
    if caps.get("--edit"):
        edit_cmd = [*navig_argv(), "distribution", "broadcast", "edit",
                    "--workspace", str(ws.path)]
        argv += ["--edit", json.dumps(edit_cmd)]
    if caps.get("--regenerate"):
        regen_cmd = [*navig_argv(), "distribution", "broadcast", "regenerate",
                     "--workspace", str(ws.path)]
        argv += ["--regenerate", json.dumps(regen_cmd)]
    if caps.get("--network"):
        argv += ["--network", ws.network_label]
    if caps.get("--channel"):
        argv += ["--channel", ws.channel]
    if caps.get("--queue-file"):
        argv += ["--queue-file", str(queue_file), "--position", str(position)]
    if caps.get("--scheduled-at") and slot.get("at"):
        argv += ["--scheduled-at", str(slot["at"])]
    if caps.get("--content-id") and cur.get("content_id"):
        argv += ["--content-id", cur["content_id"]]
    if cur.get("content_hash"):
        argv += ["--content-hash", cur["content_hash"]]
    if cur.get("navig_post_id") is not None:
        argv += ["--post-id", str(cur["navig_post_id"])]
    media = Path(cur["file"]) if cur.get("file") else None
    if media is not None and media.is_file():
        if cur.get("field") == "video":
            if caps.get("--video"):
                argv += ["--video", str(media)]
            else:  # an older card shows no video: deliver the text, not a broken card
                _note_card_error("this NAVIG's card takes no video")
        else:
            argv += ["--photo", str(media)]
    try:
        r = _run(argv)
    except Exception as exc:  # noqa: BLE001 — the text ping is the fallback
        _note_card_error(f"card failed: {exc}")
        if out is not None:
            out.add(f"  ! review card failed ({exc}) — falling back to the text ping")
        return False
    if r.returncode != 0:
        detail = (r.stdout + r.stderr).strip()[-300:]
        _note_card_error(f"exit {r.returncode}: {detail[-160:]}")
        if out is not None:
            out.add(f"  ! review card refused (exit {r.returncode}): {detail}")
        return False
    if out is not None:
        out.add("  review card sent to Telegram (Publish / Skip)")
    return True


# ── approve ─────────────────────────────────────────────────────────────────


def approve(ws: BroadcastWorkspace, *, dry: bool = False,
            expect_hash: str | None = None) -> Outcome:
    """Send the FROZEN post — exactly the artifact that was reviewed."""
    out = Outcome()
    expire_stale(ws, out)  # an expired approval must never publish
    cur = pending(ws)
    if not cur:
        return out.add("  nothing pending to approve")
    slot_id = cur["slot"]["id"]
    if expect_hash and cur.get("content_hash") != expect_hash:
        # the card approves only what it showed
        return Outcome(EXIT_REFUSED, [
            f"  refusing: the pending post is not the one that was reviewed "
            f"({slot_id}, hash {str(cur.get('content_hash'))[:19]}…)"])
    if slot_id in S.posted_ids(ws):
        return Outcome(EXIT_REFUSED, [
            f"  already posted {slot_id} — refusing to send again"])
    caption = cur.get("caption") or cur.get("text") or ""
    frozen = cur.get("frozen") or {}
    if frozen.get("caption_sha256") and \
            hashlib.sha256(caption.encode("utf-8")).hexdigest() != frozen["caption_sha256"]:
        return Outcome(EXIT_REFUSED, ["  approval invalidated — caption changed since freeze"])
    if cur.get("method") != "sendMessage" and frozen.get("media_sha256"):
        media = Path(cur.get("file") or "")
        if CT.file_sha(media) != frozen["media_sha256"]:
            return Outcome(EXIT_REFUSED, [
                "  approval invalidated — artifact modified since freeze"])
    # non-fatal drift note: the source moved on; approval covers the frozen bytes
    try:
        fresh = C.compose(ws, cur["slot"])
        if (fresh.get("caption") or fresh.get("text") or "") != caption:
            out.add("  note: source drifted since freeze — approval covers the "
                    "frozen artifact")
    except Exception:  # noqa: BLE001 — drift is information, never a blocker
        pass
    if cur.get("method") != "sendMessage" and not Path(cur.get("file") or "").is_file():
        return Outcome(EXIT_REFUSED, [
            f"  FAILED {slot_id}: frozen media missing ({cur.get('file')})"])
    if dry:
        return out.add(f"  dry-run: would send {slot_id} via NAVIG "
                       f"({ws.network_label})", f"  caption: {C.plain(caption)[:200]}")
    if not cur.get("content_id"):
        attach_identity(ws, cur, out)
        cur = pending(ws) or cur
    result = publish(ws, cur, slot_id, out)
    return result


def publish(ws: BroadcastWorkspace, cur: dict, slot_id: str, out: Outcome) -> Outcome:
    """Hand the approved artifact to NAVIG. There is no second transport.

    A degraded answer that means NOTHING WAS SENT is exit 3 with the resume
    hint; a degraded answer AFTER an attempt is exit 3 too, but the operator is
    told plainly not to retry blindly — re-running ``approve`` heals itself
    because the publish is idempotent and a receipt wins.
    """
    try:
        res = T.publish(ws, cur)
    except Exception as exc:  # noqa: BLE001 — never leave the operator guessing
        return Outcome(EXIT_UNSENT, out.lines + [
            f"  ABORT {slot_id}: the transport raised ({exc}) — nothing confirmed"])
    if res.get("degraded"):
        if not res.get("attempted"):
            return Outcome(EXIT_UNSENT, out.lines + [
                f"  NOT SENT {slot_id}: {res['degraded']}",
                "  nothing left this machine — fix NAVIG, then re-run approve"])
        return Outcome(EXIT_UNSENT, out.lines + [
            f"  ABORT {slot_id}: NAVIG's outcome is unknown ({res['degraded']})",
            "    the artifact may or may not be published — do NOT retry blindly.",
            "    re-run approve: a receipt or a replay settles it without a second send."])
    if res.get("ok"):
        message_id = res.get("message_id")
        url = res.get("url") or ""
        S.write_receipt(ws, slot_id, message_id, {
            "content_id": cur.get("content_id"),
            "content_hash": cur.get("content_hash"),
            "version": cur.get("version"),
            "network": "telegram",
            "project_id": ws.project_id,
            "campaign_id": ws.campaign_id,
            "transport": "navig",
            "navig_post_id": res.get("post_id"),
            "replayed": bool(res.get("replayed")),
        })
        archive_sent(ws, slot_id, cur)
        tag = "replayed" if res.get("replayed") else "sent via navig"
        return Outcome(EXIT_OK, out.lines + [f"  {tag}: {url or slot_id}"])
    reason = res.get("reason") or "unknown failure"
    code = res.get("code")
    if code in ("expired", "approval_required"):
        return Outcome(EXIT_REFUSED, out.lines + [
            f"  ABORT {slot_id}: NAVIG refused ({code}) — {reason}"])
    return Outcome(EXIT_UNSENT, out.lines + [
        f"  FAILED {slot_id}: {reason}",
        "  nothing was published — the pending post is still frozen and ready"])


def archive_sent(ws: BroadcastWorkspace, slot_id: str, cur: dict) -> None:
    """Shared post-send bookkeeping: park the frozen dir, mark the contract."""
    src = ws.pending_dir / slot_id
    dst = ws.pending_dir / "sent" / slot_id
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.move(str(src), str(dst))
    ws.pending_current.unlink(missing_ok=True)
    if cur.get("content_id"):
        try:
            CT.mark_approved(ws, cur["content_id"])
        except Exception:  # noqa: BLE001 — a contract write is bookkeeping
            pass


def skip(ws: BroadcastWorkspace) -> Outcome:
    out = Outcome()
    expire_stale(ws, out)
    cur = pending(ws)
    if not cur:
        return out.add("  nothing pending to skip")
    slot_id = cur["slot"]["id"]
    src = ws.pending_dir / slot_id
    dst = ws.pending_dir / "skipped" / slot_id
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.move(str(src), str(dst))
    ws.pending_current.unlink(missing_ok=True)
    drop_draft(ws, cur.get("content_id"), "skipped", out)
    return out.add(f"  SKIPPED {slot_id} — nothing was sent")


def resend_card(ws: BroadcastWorkspace) -> Outcome:
    out = Outcome()
    cur = pending(ws)
    if not cur:
        return out.add("  nothing pending")
    cur = {**cur, "navig_post_id": cur.get("navig_post_id")}
    ok = send_card(ws, cur, out)
    return Outcome(EXIT_OK if ok else EXIT_REFUSED, out.lines)


# ── edit / regenerate (the card's ✏️ and 🔄) ─────────────────────────────────


def apply_caption(ws: BroadcastWorkspace, caption: str) -> Outcome:
    """Re-freeze the pending post with a new caption; print the card payload.

    The card's edit hook (and ``--caption-file``) lands here. The caption is the
    only thing a human rewrites, so the identity is rebuilt — a new version, a
    new hash — and NAVIG's draft is replaced rather than patched.
    """
    cur = pending(ws)
    if not cur:
        return Outcome(EXIT_REFUSED, ["  nothing pending to edit"])
    caption = (caption or "").strip()
    if not caption:
        return Outcome(EXIT_REFUSED, ["  refusing an empty caption"])
    out = Outcome()
    slot = cur["slot"]
    directory = pending_dir(ws, cur)
    directory.mkdir(parents=True, exist_ok=True)
    if cur.get("method") == "sendMessage":
        cur["text"] = caption
        composed = {"method": "sendMessage", "text": caption}
    else:
        cur["caption"] = caption
        composed = {"method": cur.get("method"), "file": cur.get("file"),
                    "field": cur.get("field", "photo"), "caption": caption}
        (directory / "caption.txt").write_text(caption, encoding="utf-8")
    try:
        manifest = CT.manifest_from(ws, slot, composed, frozen_dir=directory)
        _, version = CT.write_contract(ws, manifest)
    except Exception as exc:  # noqa: BLE001 — the operator's edit must not be lost
        cur["frozen"] = {"caption_sha256":
                         hashlib.sha256(caption.encode("utf-8")).hexdigest()}
        _write_current(ws, cur)
        return Outcome(EXIT_UNSENT, [
            f"  ! identity re-freeze failed ({exc}) — caption updated, hash unchanged"])
    cur["content_id"] = manifest["content_id"]
    cur["content_hash"] = manifest["content_hash"]
    cur["version"] = version
    frozen = {"caption_sha256": hashlib.sha256(caption.encode("utf-8")).hexdigest()}
    if cur.get("method") != "sendMessage" and cur.get("file"):
        digest = CT.file_sha(Path(cur["file"]))
        if digest:
            frozen["media_sha256"] = digest
    cur["frozen"] = frozen
    _write_current(ws, cur)
    # keep NAVIG's draft in step with the new version: replace, never patch
    drop_draft(ws, cur.get("content_id"), "caption edited", out)
    cur["navig_post_id"] = None
    _write_current(ws, cur)
    submit(ws, cur, out)
    cur = pending(ws) or cur
    out.add("  CAPTION UPDATED — the card now shows the new version")
    out.payload = card_payload(ws, cur)
    return out


def apply_caption_file(ws: BroadcastWorkspace, path: str) -> Outcome:
    try:
        caption = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return Outcome(EXIT_REFUSED, [f"  cannot read the new caption: {exc}"])
    return apply_caption(ws, caption)


REGENERATE_SYSTEM = (
    "You write the English captions for {network}, a channel of a fictional "
    "world. Stay inside the canon of the project context. Voice: short, "
    "factual, slightly ominous, no hype, no exclamation marks, no emoji. "
    "Rules that are absolute for this channel: no links, no keys, no signup "
    "asks, no hashtags, {language} only, at most 240 characters across 1-3 "
    'sentences. Return ONLY a JSON object: {{"caption": "..."}} — no markdown '
    "fences, no commentary."
)


def _extract_caption(raw: str) -> str:
    """Tolerate a model that wraps the JSON in fences or prose."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text.split("\n", 1)[1] if "\n" in text else text
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            for key in ("caption", "body", "text", "post"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    except ValueError:
        pass
    match = re.search(r'"caption"\s*:\s*"(.*?)"', text, flags=re.S)
    if match:
        try:
            return json.loads(f'"{match.group(1)}"').strip()
        except ValueError:
            return match.group(1).strip()
    return C.plain(text)


def regenerate(ws: BroadcastWorkspace) -> Outcome:
    """Rewrite the pending body from the project's own context (NAVIG's LLM)."""
    cur = pending(ws)
    if not cur:
        return Outcome(EXIT_REFUSED, ["  nothing pending to regenerate"])
    try:
        from navig.llm.generate import llm_generate
    except Exception as exc:  # noqa: BLE001 — no model route, nothing written
        return Outcome(EXIT_UNSENT, [f"  regenerate unavailable: {exc}"])
    current = cur.get("caption") or cur.get("text") or ""
    match = re.match(r"(?s)^\s*(<b>.*?</b>)\s*(.*)$", current)
    title_html = match.group(1) if match else ""
    body = (match.group(2) if match else current).strip()
    queue = []
    for other in S.build_schedule(ws):
        mark = "  <- THIS POST (rewrite it)" if \
            other["id"] == cur["slot"]["id"] else ""
        queue.append(f"- [{other['day']}] {S.slot_label(ws, other)}: "
                     f"{C.slot_caption(ws, other)}{mark}")
    prompt = (
        "PROJECT CONTEXT:\n" + C.project_context(ws)
        + "\n\nEVERY OTHER POST IN THIS CHANNEL'S QUEUE (for voice, continuity "
          "and canon — do not repeat their lines):\n" + "\n".join(queue)
        + f"\n\nTHIS POST'S FIXED TITLE: {C.plain(title_html) or '(none)'}\n"
          f"CURRENT CAPTION BODY:\n{C.plain(body)}\n\n"
          "Rewrite the body only. Same voice and canon, at most 240 characters, "
          "1-3 short sentences. No hashtags, no links, no signup ask. "
          'Return {"caption": "..."} only.'
    )
    try:
        raw = llm_generate(
            [{"role": "system",
              "content": REGENERATE_SYSTEM.format(network=ws.network_label,
                                                  language=ws.language)},
             {"role": "user", "content": prompt}],
            mode="big_tasks", temperature=0.8, timeout=150)
    except Exception as exc:  # noqa: BLE001 — a dead model never loses the post
        return Outcome(EXIT_UNSENT, [f"  ! regenerate failed ({exc}) — pending unchanged"])
    new_body = _extract_caption(raw).strip().strip('"').strip()
    if not new_body:
        return Outcome(EXIT_UNSENT, ["  ! regenerate returned an empty caption"])
    if len(new_body) > 600:
        new_body = new_body[:600].rsplit(" ", 1)[0].rstrip(".,;:") + "…"
    import html as _html

    caption = f"{title_html}\n\n{_html.escape(new_body)}" if title_html \
        else _html.escape(new_body)
    return apply_caption(ws, caption)


# ── send now (operator override) ────────────────────────────────────────────


def send_slot(ws: BroadcastWorkspace, slot: dict, *, dry: bool = False) -> Outcome:
    """Freeze and publish one slot in a single step — the operator asked for it."""
    if dry:
        composed = C.compose(ws, slot)
        if composed.get("missing"):
            return Outcome(EXIT_OK, [
                f"  SKIP {slot['id']}: {Path(composed['file']).name} not built yet"])
        return Outcome(EXIT_OK, [
            f"  would send {slot['id']} to {ws.network_label}",
            f"  caption: {C.plain(composed.get('caption') or composed.get('text') or '')[:400]}"])
    frozen = freeze(ws, slot)
    if frozen.code != EXIT_OK:
        return frozen
    approved = approve(ws)
    return Outcome(approved.code, frozen.lines + approved.lines, approved.payload)
