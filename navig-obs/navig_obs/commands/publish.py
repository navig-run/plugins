"""`navig obs publish` — a session's character clips, each waiting for your yes.

    navig obs publish --to telegram:<chat id>       # cut, upload, park, send cards
    navig obs publish --dry-run                     # what would be parked; touch nothing
    navig obs publish --resend-card                 # a card that never arrived, again

Nothing is posted by this command. For every clip of the session (cut by the
same code as `navig obs clips`):

1. the clip is uploaded to the brain's Studio (``POST /api/deck/studio/media``) —
   the gateway this machine talks to, which is where the scheduler runs;
2. a Studio post is created with ``approval_policy: required`` and an expiry, so
   it stays parked until approved and can never go out after the card expires;
3. a review card is created **on the brain host** (``navig social card`` over
   ``navig run``), bound to that post and its content hash. ✅ Publish records the
   approval on the brain and its scheduler posts it; ⏭ Skip rejects the post.

The card has to live on the brain: a card created here would only be mirrored
there, and its press would be handed back to a card runner on this machine.

Re-running is safe: a clip whose content id already has a post is reported, not
uploaded or carded again (``--resend-card`` re-sends the card of a post still
waiting for a decision). Ids are ``<character>:<session id>:<NN>``.

Config: ``obs.publish.to`` (``telegram:<chat id>``), ``obs.publish.host`` (the
navig host the brain runs on; default: the active host).
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any

import typer

from navig_obs.commands._common import console, emit, fail, notice, ok, request_optional
from navig_obs.commands.clips import build_clips, read_json, resolve_session
from navig_obs.show import moments
from navig_obs.show.settings import _cfg

CAPTION_MAX = 1000  # Telegram caps a media caption at 1024
PUBLISHED_FILE = "published.json"
NAVIG_TOKEN = "@NAVIG@"  # the brain's navig binary, resolved in its own shell


# ── seams (tests replace these) ──────────────────────────────────────────────
def _gw(method: str, path: str, **kwargs: Any) -> Any:
    """One authenticated call to the gateway this machine is linked to."""
    from navig.gateway_client import gateway_request  # lazy: standalone has no navig

    return gateway_request(method, path, timeout=kwargs.pop("timeout", 60), **kwargs)


def _run_remote(script: str, host: str | None) -> tuple[int, str]:
    """Run a shell script on the brain host through `navig run` → (rc, stdout)."""
    env = dict(os.environ)
    if host:
        env["NAVIG_ACTIVE_HOST"] = host
    # The raw script goes in on stdin and navig base64-encodes it ONCE. Passing an
    # already-encoded argument instead relies on `navig run` guessing that it is
    # base64 — a guess that failed for a card script (measured 2026-12-17: the
    # remote shell ran the base64 text itself, exit 127).
    proc = subprocess.run(  # noqa: S603 — fixed argv, the script travels on stdin
        ["navig", "run", "--json", "--b64", "--stdin"], input=script,
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=300,
    )
    out = proc.stdout or ""
    start = out.find("{")
    try:
        data = json.loads(out[start:]) if start >= 0 else {}
    except ValueError:
        data = {}
    if not data:
        return proc.returncode or 1, (proc.stderr or out)[-400:]
    return int(data.get("returncode", 1)), (data.get("stdout") or "") + (data.get("stderr") or "")


def _recording_active() -> bool | None:
    st = request_optional("GetRecordStatus")
    return None if st is None else bool(st.get("outputActive"))


# ── pieces ───────────────────────────────────────────────────────────────────
def _body(resp: Any) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        return {}
    if resp.status_code >= 400 or data.get("ok") is False:
        raise RuntimeError(f"gateway {resp.status_code}: {data.get('error') or str(data)[:200]}")
    inner = data.get("data")
    return inner if isinstance(inner, dict) else data


def parse_target(raw: str) -> tuple[str, str]:
    """``telegram:<chat id>`` (or a bare chat id) → (network, target)."""
    net, sep, tgt = raw.strip().partition(":")
    if not sep:
        net, tgt = "telegram", net
    net, tgt = net.strip().lower(), tgt.strip()
    if net != "telegram" or not tgt.lstrip("-").isdigit():
        raise ValueError(f"{raw!r} is not telegram:<numeric chat id>")
    return net, tgt


def caption_for(clip: dict[str, Any], lang: str = "en") -> str:
    """The post text: what the character says in the clip; else the show profile's
    line for what happens in it (``character.clipCaptions.<kind>.<lang>``, English
    when that language has none); else the kinds by name."""
    said = [str(c.get("text") or "").strip() for c in clip.get("captions") or []]
    text = "\n".join(t for t in said if t) or _kind_caption(clip.get("kinds") or [], lang)
    return text[:CAPTION_MAX]


def _kind_caption(kinds: list[str], lang: str) -> str:
    from navig_obs.show import profile as profile_mod

    table = profile_mod.active().get("character.clipCaptions") or {}
    for kind in kinds:
        per_lang = table.get(kind) or {}
        line = str(per_lang.get(lang) or per_lang.get("en") or "").strip()
        if line:
            return line
    return " · ".join(kinds) or "clip"


def content_id_for(session_id: str, index: int) -> str:
    return f"{moments.character()}:{session_id}:{index:02d}"


def _existing(content_id: str) -> dict[str, Any] | None:
    posts = _body(_gw("GET", "/api/deck/studio/posts", params={"content_id": content_id})).get("posts") or []
    for p in posts:  # the route filters, but match exactly anyway
        if p.get("content_id") == content_id:
            return p
    return None


def _upload(path: Path) -> str:
    with path.open("rb") as fh:
        meta = _body(_gw("POST", "/api/deck/studio/media",
                         files={"file": (path.name, fh, "video/mp4")}, timeout=300))
    brain_path = meta.get("path")
    if not brain_path:
        raise RuntimeError("the brain stored the clip but named no path")
    return str(brain_path)


def _create_post(cid: str, caption: str, brain_path: str, name: str, target: tuple[str, str],
                 ttl: timedelta) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    payload = {
        "external": {"content_id": cid, "approval_policy": "required",
                     "campaign_id": f"{moments.character()}-clips"},
        "body": caption,
        "content": {"body": caption, "media": [{"path": brain_path, "kind": "video", "filename": name}]},
        "targets": [{"network": target[0], "target": target[1]}],
        "status": "scheduled", "schedule_kind": "once",
        "run_at": now.strftime(stamp), "expires_at": (now + ttl).strftime(stamp),
    }
    env = _body(_gw("POST", "/api/deck/studio/posts", json=payload))
    if not env.get("post_id"):
        raise RuntimeError(f"no post id in the brain's answer: {str(env)[:200]}")
    return env


def card_script(*, title: str, brain_path: str, caption: str, post_id: int, content_hash: str,
                content_id: str, ttl_hours: float) -> str:
    """The shell the brain runs: `navig social card` bound to the Studio post."""
    approve = json.dumps([NAVIG_TOKEN, "social", "track", content_id])
    skip = json.dumps([NAVIG_TOKEN, "social", "reject", str(post_id), "--reason", "skipped on the card"])
    q = shlex.quote
    return (
        'N=$(command -v navig 2>/dev/null || echo "$HOME/.local/bin/navig")\n'
        f'A=$(printf %s {q(approve)} | sed "s#{NAVIG_TOKEN}#$N#")\n'
        f'S=$(printf %s {q(skip)} | sed "s#{NAVIG_TOKEN}#$N#")\n'
        f'"$N" social card --title {q(title)} --video {q(brain_path)} --caption {q(caption)}'
        f" --post-id {int(post_id)} --content-hash {q(content_hash)} --content-id {q(content_id)}"
        f' --ttl-hours {ttl_hours:g} --approve "$A" --skip "$S" --json\n'
    )


def _send_card(clip: dict[str, Any], cid: str, post: dict[str, Any], brain_path: str,
               ttl_hours: float, host: str | None, caption: str) -> dict[str, Any]:
    kinds = " + ".join(clip.get("kinds") or []) or "clip"
    script = card_script(
        title=f"{moments.character()} clip · {kinds}", brain_path=brain_path,
        caption=caption, post_id=int(post["post_id"]),
        content_hash=str(post.get("content_hash") or ""), content_id=cid, ttl_hours=ttl_hours,
    )
    rc, out = _run_remote(script, host)
    if rc != 0:
        raise RuntimeError(f"card not sent (exit {rc}): {out.strip()[-300:]}")
    start = out.rfind("{")
    try:
        return json.loads(out[start:]) if start >= 0 else {}
    except ValueError:
        return {}


def _close_session(sdir: Path) -> bool:
    """A finished recording's session gets its endEpoch (contract 7). True if closed now."""
    record = read_json(sdir / "session.json")
    if record.get("endEpoch") is not None:
        return False
    record["endEpoch"] = int(datetime.now(timezone.utc).timestamp() * 1000)
    moments._write_json(sdir / "session.json", record)  # noqa: SLF001
    return True


def publish(
    session: Annotated[
        str | None, typer.Option("--session", help="Session dir (default: the newest with character moments).")
    ] = None,
    to: Annotated[
        str | None, typer.Option("--to", help="Where approved clips go: telegram:<chat id> (or obs.publish.to).")
    ] = None,
    host: Annotated[
        str | None, typer.Option("--host", help="navig host the brain runs on (or obs.publish.host; default active).")
    ] = None,
    recording: Annotated[str | None, typer.Option("--recording", help="The recording file.")] = None,
    focus: Annotated[float, typer.Option("--focus", min=0.0, max=1.0, help="Crop centre, 0..1.")] = 0.82,
    layout: Annotated[str, typer.Option("--layout", help="square | tall.")] = "square",
    ttl_hours: Annotated[
        float, typer.Option("--ttl-hours", min=1.0, max=168.0, help="Card and post expiry.")
    ] = 26.0,
    resend_card: Annotated[
        bool, typer.Option("--resend-card", help="Re-send the card of a post still waiting for a decision.")
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be parked; upload nothing.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Park each character clip on the brain for approval, with a Telegram review card."""
    raw_to = to or _cfg("obs.publish.to")
    if not raw_to:
        fail("no destination — pass --to telegram:<chat id> or set obs.publish.to "
             "(the chat ids the brain can post to: GET /api/deck/studio/networks)", 2)
    try:
        target = parse_target(raw_to)
    except ValueError as exc:
        fail(str(exc), 2)
    brain_host = host or _cfg("obs.publish.host") or None

    sdir = resolve_session(session)
    if not dry_run and _recording_active():
        fail("OBS is still recording — stop the recording first (a clip needs the finished file)")
    b = build_clips(sdir, recording=recording, focus=focus, layout=layout, dry_run=dry_run)
    session_id = str(b["record"].get("sessionId") or sdir.name)
    lang = str(b["record"].get("lang") or "en")
    clips = ([{"file": None, **c.to_json()} for c in b["plan"]] if dry_run else (b["results"] or []))
    if not clips:
        notice(f"no character moments in {sdir} — nothing to publish")
        return
    if not dry_run:
        _close_session(sdir)

    rows: list[dict[str, Any]] = []
    failed = 0
    for i, clip in enumerate(clips, 1):
        cid = content_id_for(session_id, i)
        row: dict[str, Any] = {"content_id": cid, "file": clip.get("file"), "kinds": clip.get("kinds"),
                               "caption": caption_for(clip, lang)}
        try:
            prior = _existing(cid)
            if prior is not None:
                row.update(post_id=prior.get("id"), state="exists",
                           approval=prior.get("approval_state"), status=prior.get("status"))
                waiting = prior.get("approval_state") == "pending" and prior.get("status") == "scheduled"
                if resend_card and waiting and not dry_run:
                    brain_path = ((prior.get("content") or {}).get("media") or [{}])[0].get("path", "")
                    env = {"post_id": prior["id"], "content_hash": prior.get("content_hash")}
                    row["card"] = _send_card(clip, cid, env, brain_path, ttl_hours, brain_host,
                                             row["caption"])
                    row["state"] = "card re-sent"
            elif dry_run:
                row["state"] = "would park"
            else:
                path = Path(str(clip["file"]))
                brain_path = _upload(path)
                env = _create_post(cid, row["caption"], brain_path, path.name, target,
                                   timedelta(hours=ttl_hours))
                post = {"post_id": env["post_id"],
                        "content_hash": (env.get("version") or {}).get("content_hash")}
                row.update(post_id=post["post_id"], state="parked", brain_path=brain_path)
                try:
                    row["card"] = _send_card(clip, cid, post, brain_path, ttl_hours, brain_host,
                                             row["caption"])
                    row["state"] = "awaiting your tap"
                except Exception as exc:  # noqa: BLE001 — the post stays parked; say how to recover
                    failed += 1
                    row.update(state="card failed", error=str(exc))
        except Exception as exc:  # noqa: BLE001 — one clip's failure never hides the others
            failed += 1
            row.update(state="failed", error=str(exc))
        rows.append(row)

    data = {"session": str(sdir), "to": f"{target[0]}:{target[1]}", "host": brain_host,
            "dry_run": dry_run, "clips": rows}
    if not dry_run and b.get("out_dir"):
        (Path(b["out_dir"]) / PUBLISHED_FILE).write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if as_json:
        emit(data, as_json=True)
    else:
        for r in rows:
            line = f"{r['content_id']}  {r['state']}"
            if r.get("post_id"):
                line += f"  (post {r['post_id']})"
            if r.get("error"):
                console.print(f"[red]✗[/red] {line} — {r['error']}")
            else:
                ok(line)
        if any(r["state"] == "card failed" for r in rows):
            notice("the post is parked and expires on its own; re-send the card: navig obs publish --resend-card")
    if failed:
        raise typer.Exit(1)
