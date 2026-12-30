"""The broadcast pipeline: identity, guards, approvals and the transport contract.

A fake project is built per test (a ``channel.json`` with a ``broadcast`` block
plus five stub modules) so nothing here depends on the operator's real channel
folder, on Telegram, or on NAVIG being up. ``_run`` is stubbed out, which is
what keeps ``freeze`` from paging a real phone.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from navig_distribution.broadcast import calendar as BC
from navig_distribution.broadcast import contract as CT
from navig_distribution.broadcast import schedule as BS
from navig_distribution.broadcast import staging as ST
from navig_distribution.broadcast import status as BSTAT
from navig_distribution.broadcast import transport as T
from navig_distribution.broadcast.workspace import BroadcastWorkspace

STUB_MODULES = {
    "stub_build.py": "def flat(data):\n    return dict(data)\n",
    "stub_live.py": "def fetch(strict=False):\n    return {'cities': 7, 'seats': 3}\n",
    "stub_publish.py": (
        "TX_POSTS = {'900': {'en': 'Stub dispatch — the rest of the words.'}}\n"
        "POSTS = {}\n"),
    "stub_bulletin.py": (
        "def board():\n"
        "    return {}\n"
        "\n"
        "class _Render:\n"
        "    def save(self, path):\n"
        "        from pathlib import Path\n"
        "        Path(path).write_bytes(b'stub-png')\n"
        "\n"
        "def render_page(ref, lang='en', size='wide', data=None):\n"
        "    return _Render()\n"),
    "stub_lore.py": "def pick(day):\n    return {'en': '<b>Lore</b>\\n\\nA dispatch from the Grid.'}\n",
}


@pytest.fixture(autouse=True)
def _no_side_effects(monkeypatch):
    """No subprocess ever leaves the test: no card, no notify, no CLI."""
    monkeypatch.setattr(ST, "_run", lambda argv, timeout=180.0: SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(ST, "_CARD_ERROR", "", raising=False)
    monkeypatch.setattr(ST, "_CARD_FLAGS", None)
    # no socket either: the transport answers "nothing there" instantly, so a
    # test never waits on the gateway or pays for importing its client. A test
    # that needs a specific answer patches _http itself, later and on top.
    monkeypatch.setattr(T, "_http", lambda *a, **k: (503, None, "no daemon in tests"))


@pytest.fixture
def ws(tmp_path: Path) -> BroadcastWorkspace:
    for name, body in STUB_MODULES.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    (tmp_path / "CAMPAIGN.md").write_text("# Campaign\nStay in canon.\n", encoding="utf-8")
    config = {
        "master": "out/ALL-TEXTS.md",
        "broadcast": {
            "channel": "@testchan",
            "timezone": "Europe/Paris",
            "hour": 10,
            "language": "en",
            "project_id": "demo",
            "campaign_id": "wave-test",
            "title_prefix": "DEMO channel",
            "state_dir": "out/telegram",
            "contracts_dir": "out/contracts",
            "telegram_target": "-100123",
            "connected": [],
            "rotation": ["text-n1", "text-n2"],
            "pinned": {},
            "texts": {"n1": "<b>{cities}</b> cities are dark.\n\nAnother day.",
                      "n2": "<b>Second</b> dispatch.\n\nText."},
            "modules": {"values": ["stub_build", "stub_live"],
                        "publish": "stub_publish",
                        "bulletin": "stub_bulletin",
                        "lore": "stub_lore"},
        },
    }
    (tmp_path / "channel.json").write_text(json.dumps(config), encoding="utf-8")
    return BroadcastWorkspace.load(tmp_path)


def _slot(ws: BroadcastWorkspace) -> dict:
    return BS.build_schedule(ws, days=3)[0]


# ── schedule ────────────────────────────────────────────────────────────────

def test_schedule_extension_never_rewrites_a_known_day(ws: BroadcastWorkspace):
    first = BS.build_schedule(ws, days=3)
    assert len(first) == 3
    frozen = json.loads(ws.schedule_path.read_text(encoding="utf-8"))
    again = BS.build_schedule(ws, days=3)
    assert again == first
    assert json.loads(ws.schedule_path.read_text(encoding="utf-8")) == frozen


def test_pinned_day_holds_its_own_position(ws: BroadcastWorkspace):
    config = json.loads((ws.path / "channel.json").read_text(encoding="utf-8"))
    # The builder extends from TOMORROW, so that is the earliest pinnable day.
    target = (ws.now().date() + timedelta(days=1)).isoformat()
    config["broadcast"]["pinned"] = {target: ["text", "n2"]}
    (ws.path / "channel.json").write_text(json.dumps(config), encoding="utf-8")
    reloaded = BroadcastWorkspace.load(ws.path)
    today = [s for s in BS.build_schedule(reloaded, days=3) if s["day"] == target]
    assert today, "the pinned day must exist"
    assert today[0]["ref"] == "n2"


# ── identity ────────────────────────────────────────────────────────────────

def test_content_hash_is_the_documented_canonical_form(ws: BroadcastWorkspace):
    slot = _slot(ws)
    manifest = CT.build(ws, slot, composed={"method": "sendMessage", "text": "<b>A</b>\n\nB"})
    payload = {
        "titles": manifest["titles"],
        "captions": manifest["captions"],
        "language": manifest["language"],
        "hashtags": sorted(manifest["hashtags"]),
        "media": sorted(({"role": m["role"], "sha256": m["sha256"]}
                         for m in manifest["media"] if m["state"] == "built"),
                        key=lambda m: m["role"]),
        "thumbs": [],
        "subtitles": [],
        "destinations": [{"network": d["network"], "account": d["account"]}
                         for d in sorted(manifest["destinations"],
                                         key=lambda d: d["network"])],
    }
    import hashlib

    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    assert manifest["content_hash"] == "sha256:" + hashlib.sha256(blob.encode()).hexdigest()


def test_a_channel_that_already_published_keeps_its_namespace(ws: BroadcastWorkspace):
    # the id is the join key with everything NAVIG already knows; a channel that
    # migrates into the plugin must not acquire a second identity under a new prefix
    config = json.loads((ws.path / "channel.json").read_text(encoding="utf-8"))
    config["broadcast"]["content_id_prefix"] = "schema:wave1:"
    (ws.path / "channel.json").write_text(json.dumps(config), encoding="utf-8")
    kept = BroadcastWorkspace.load(ws.path)
    assert CT.content_id_prefix(kept) == "schema:wave1:"
    assert CT.stable_content_id(kept, "2026-11-29-tx-006") == "schema:wave1:2026-11-29-tx-006"
    assert CT.weekly_content_id(kept, "2026-11-02", "door") == \
        "schema:wave1:weekly:2026-11-02-door"


def test_a_different_destination_set_is_a_different_content(ws: BroadcastWorkspace):
    slot = _slot(ws)
    one = CT.build(ws, slot, dests=["telegram"],
                   composed={"method": "sendMessage", "text": "<b>A</b>\n\nB"})
    two = CT.build(ws, slot, dests=["telegram", "instagram"],
                   composed={"method": "sendMessage", "text": "<b>A</b>\n\nB"})
    assert one["content_id"] == two["content_id"], "the slot id never moves"
    assert CT.content_hash(one) != CT.content_hash(two), "a new plan is a new version"


def test_contract_versions_up_and_resets_approval_on_change(ws: BroadcastWorkspace):
    slot = _slot(ws)
    first = CT.build(ws, slot, composed={"method": "sendMessage", "text": "<b>A</b>\n\nB"})
    path, version = CT.write_contract(ws, first)
    assert version == 1
    CT.mark_approved(ws, first["content_id"])
    same = CT.build(ws, slot, composed={"method": "sendMessage", "text": "<b>A</b>\n\nB"})
    _, version_same = CT.write_contract(ws, same)
    assert version_same == 1, "an unchanged hash must not bump the version"
    changed = CT.build(ws, slot, composed={"method": "sendMessage", "text": "<b>A</b>\n\nC"})
    _, version_changed = CT.write_contract(ws, changed)
    assert version_changed == 2
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["approval"]["state"] == "pending"
    assert len(stored["versions"]) == 2


def test_validation_refuses_a_link_or_an_empty_caption(ws: BroadcastWorkspace):
    slot = _slot(ws)
    with_link = CT.build(ws, slot,
                         composed={"method": "sendMessage", "text": "<b>A</b>\n\nsee https://x.y"})
    assert any("http" in e for e in CT.validate(ws, with_link))
    empty = CT.build(ws, slot, composed={"method": "sendMessage", "text": "   "})
    assert any("caption" in e for e in CT.validate(ws, empty))


# ── freeze ──────────────────────────────────────────────────────────────────

def test_freeze_writes_the_artifact_and_its_identity(ws: BroadcastWorkspace):
    slot = _slot(ws)
    out = ST.freeze(ws, slot)
    assert out.code == ST.EXIT_OK, out.render()
    current = ST.pending(ws)
    assert current is not None
    assert current["content_id"] == CT.stable_content_id(ws, slot["id"])
    assert current["content_hash"].startswith("sha256:")
    directory = ST.pending_dir(ws, current)
    assert (directory / "caption.txt").read_text(encoding="utf-8") == current["text"]
    assert current["frozen"]["caption_sha256"]


def test_freeze_refuses_a_second_pending(ws: BroadcastWorkspace):
    slot = _slot(ws)
    ST.freeze(ws, slot)
    again = ST.freeze(ws, slot)
    assert again.code == ST.EXIT_OK
    assert any("pending already waiting" in line for line in again.lines)


# ── approve guards ──────────────────────────────────────────────────────────

def test_approve_refuses_a_hash_that_was_not_reviewed(ws: BroadcastWorkspace):
    ST.freeze(ws, _slot(ws))
    out = ST.approve(ws, expect_hash="sha256:deadbeef")
    assert out.code == ST.EXIT_REFUSED
    assert any("not the one that was reviewed" in line for line in out.lines)
    assert ST.pending(ws) is not None, "a refusal must leave the post frozen"


def test_approve_refuses_a_caption_changed_after_freeze(ws: BroadcastWorkspace):
    ST.freeze(ws, _slot(ws))
    current = ST.pending(ws)
    current["text"] = "<b>TAMPERED</b>\n\nDifferent words."
    ws.pending_current.write_text(json.dumps(current), encoding="utf-8")
    out = ST.approve(ws)
    assert out.code == ST.EXIT_REFUSED
    assert any("caption changed since freeze" in line for line in out.lines)


def test_approve_refuses_a_media_post_whose_artifact_changed(ws: BroadcastWorkspace):
    # a channel that posts images must not send a re-rendered picture the reviewer
    # never saw — the guard is on the frozen bytes, not on the slot
    config = json.loads((ws.path / "channel.json").read_text(encoding="utf-8"))
    config["broadcast"]["rotation"] = ["tx-900"]
    (ws.path / "channel.json").write_text(json.dumps(config), encoding="utf-8")
    media_ws = BroadcastWorkspace.load(ws.path)
    ST.freeze(media_ws, _slot(media_ws))
    current = ST.pending(media_ws)
    assert current["method"] != "sendMessage", "this slot must carry media"
    Path(current["file"]).write_bytes(b"not the reviewed bytes")
    out = ST.approve(media_ws)
    assert out.code == ST.EXIT_REFUSED
    assert any("artifact modified since freeze" in line for line in out.lines)


def test_approve_refuses_a_second_send_of_a_posted_slot(ws: BroadcastWorkspace):
    slot = _slot(ws)
    ST.freeze(ws, slot)
    BS.write_receipt(ws, slot["id"], 42, {"network": "telegram"})
    out = ST.approve(ws)
    assert out.code == ST.EXIT_REFUSED
    assert any("already posted" in line for line in out.lines)


def test_approve_dry_run_sends_nothing(ws: BroadcastWorkspace, monkeypatch):
    called = {"publish": 0}

    def _boom(*a, **k):
        called["publish"] += 1
        raise AssertionError("dry-run must not publish")

    monkeypatch.setattr(T, "publish", _boom)
    ST.freeze(ws, _slot(ws))
    out = ST.approve(ws, dry=True)
    assert out.code == ST.EXIT_OK
    assert called["publish"] == 0
    assert ST.pending(ws) is not None


# ── approve happy path ──────────────────────────────────────────────────────

def _ok_publish(monkeypatch, **overrides):
    def _fake(ws, current=None, **kwargs):
        return {"ok": True, "message_id": 99, "post_id": 7,
                "url": "https://t.me/testchan/99", **overrides}

    monkeypatch.setattr(T, "publish", _fake)


def test_approve_records_a_receipt_and_archives_the_post(ws: BroadcastWorkspace, monkeypatch):
    slot = _slot(ws)
    _ok_publish(monkeypatch)
    ST.freeze(ws, slot)
    out = ST.approve(ws)
    assert out.code == ST.EXIT_OK, out.render()
    receipts = BS.receipts(ws)
    assert receipts and receipts[-1]["message_id"] == 99
    assert receipts[-1]["transport"] == "navig"
    assert (ws.pending_dir / "sent" / slot["id"]).is_dir()
    assert ST.pending(ws) is None
    stored = CT.read_contract(ws, CT.stable_content_id(ws, slot["id"]))
    assert stored["approval"]["state"] == "approved"


def test_approve_after_success_says_nothing_pending(ws: BroadcastWorkspace, monkeypatch):
    _ok_publish(monkeypatch)
    ST.freeze(ws, _slot(ws))
    ST.approve(ws)
    again = ST.approve(ws)
    assert again.code == ST.EXIT_OK
    assert any("nothing pending" in line for line in again.lines)


def test_approve_aborts_when_the_outcome_is_unknown(ws: BroadcastWorkspace, monkeypatch):
    monkeypatch.setattr(T, "publish", lambda ws, current=None, **k: {
        "degraded": "post 7 never settled", "attempted": True})
    ST.freeze(ws, _slot(ws))
    out = ST.approve(ws)
    assert out.code == ST.EXIT_UNSENT
    assert any("do NOT retry blindly" in line for line in out.lines)
    assert ST.pending(ws) is not None, "an unknown outcome must keep the frozen post"


def test_approve_reports_not_sent_when_navig_cannot_be_reached(ws: BroadcastWorkspace,
                                                               monkeypatch):
    monkeypatch.setattr(T, "publish", lambda ws, current=None, **k: {
        "degraded": "connection refused", "attempted": False})
    ST.freeze(ws, _slot(ws))
    out = ST.approve(ws)
    assert out.code == ST.EXIT_UNSENT
    assert any("nothing left this machine" in line for line in out.lines)


# ── skip / expire / edit ────────────────────────────────────────────────────

def test_skip_archives_and_sends_nothing(ws: BroadcastWorkspace, monkeypatch):
    dropped = []
    monkeypatch.setattr(T, "drop", lambda ws, content_id=None, **k: dropped.append(content_id)
                        or {"ok": True})
    slot = _slot(ws)
    ST.freeze(ws, slot)
    out = ST.skip(ws)
    assert out.code == ST.EXIT_OK
    assert (ws.pending_dir / "skipped" / slot["id"]).is_dir()
    assert dropped and dropped[0]
    assert BS.receipts(ws) == []


def test_a_post_from_an_earlier_day_expires(ws: BroadcastWorkspace, monkeypatch):
    monkeypatch.setattr(T, "drop", lambda ws, content_id=None, **k: {"ok": True})
    slot = _slot(ws)
    ST.freeze(ws, slot)
    current = ST.pending(ws)
    current["slot"]["day"] = "2020-01-01"
    ws.pending_current.write_text(json.dumps(current), encoding="utf-8")
    out = ST.Outcome()
    ST.expire_stale(ws, out)
    assert any("EXPIRED" in line for line in out.lines)
    assert ST.pending(ws) is None
    assert (ws.pending_dir / "expired" / slot["id"]).is_dir()


def test_edit_refreezes_a_new_version_and_prints_a_card_payload(ws: BroadcastWorkspace):
    slot = _slot(ws)
    ST.freeze(ws, slot)
    before = ST.pending(ws)["version"]
    out = ST.apply_caption(ws, "<b>Edited</b>\n\nNew words entirely.")
    assert out.code == ST.EXIT_OK, out.render()
    after = ST.pending(ws)
    assert after["version"] > before
    assert after["text"] == "<b>Edited</b>\n\nNew words entirely."
    assert out.payload["networks"] == ["Telegram @testchan"]
    assert out.payload["approve_argv"][-2:] == ["--expect-hash", after["content_hash"]]


def test_edit_refuses_an_empty_caption(ws: BroadcastWorkspace):
    ST.freeze(ws, _slot(ws))
    out = ST.apply_caption(ws, "   ")
    assert out.code == ST.EXIT_REFUSED


# ── transport ───────────────────────────────────────────────────────────────

def test_transport_is_off_when_the_owner_says_off(monkeypatch):
    monkeypatch.setenv("NAVIG_BROADCAST_TRANSPORT", "off")
    assert T.enabled() is False


def test_resolve_target_prefers_the_declared_handle_target(ws: BroadcastWorkspace):
    assert T.resolve_target(ws) == "-100123"


def test_resolve_target_falls_back_to_navigs_catalogue(ws: BroadcastWorkspace, monkeypatch):
    config = json.loads((ws.path / "channel.json").read_text(encoding="utf-8"))
    config["broadcast"].pop("telegram_target")
    (ws.path / "channel.json").write_text(json.dumps(config), encoding="utf-8")
    bare = BroadcastWorkspace.load(ws.path)
    monkeypatch.setattr(T, "_catalog_rooms", lambda: [
        {"username": "testchan", "chat_id": -100777, "type": "channel"},
        {"username": "other", "chat_id": -1, "type": "channel"},
    ])
    assert T.resolve_target(bare) == "-100777"


def test_publish_replays_instead_of_sending_twice(ws: BroadcastWorkspace, monkeypatch):
    ST.freeze(ws, _slot(ws))
    monkeypatch.setattr(T, "_find_post", lambda content_id: {"post": {
        "id": 11, "status": "published", "version": 1, "content_hash": "sha256:x",
        "content": {"approval_policy": "auto"},
        "receipts": [{"network": "telegram", "ok": True,
                      "url": "https://t.me/testchan/5"}]}})
    monkeypatch.setattr(T, "_http", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("a replay must not POST")))
    result = T.publish(ws)
    assert result["ok"] and result["replayed"] is True


def test_publish_reads_a_policy_refusal_as_final(ws: BroadcastWorkspace, monkeypatch):
    ST.freeze(ws, _slot(ws))
    monkeypatch.setattr(T, "_find_post", lambda content_id: {"post": {
        "id": 12, "status": "scheduled", "version": 1, "content_hash": "sha256:x",
        "content": {"approval_policy": "auto"}, "receipts": []}})
    monkeypatch.setattr(T, "_http", lambda method, path, payload=None, **k: (
        410, {"ok": False, "error": "expired"}, None))
    result = T.publish(ws)
    assert result.get("ok") is not True
    assert result.get("code") in ("expired", "approval_required")


def test_publish_reports_an_unreachable_daemon_without_claiming_an_attempt(
        ws: BroadcastWorkspace, monkeypatch):
    ST.freeze(ws, _slot(ws))
    monkeypatch.setattr(T, "_find_post", lambda content_id: {
        "degraded": "connection refused", "attempted": False})
    result = T.publish(ws)
    assert result["degraded"] == "connection refused"
    assert result["attempted"] is False


# ── status + calendar ───────────────────────────────────────────────────────

def test_status_reads_the_local_ledger(ws: BroadcastWorkspace, monkeypatch):
    monkeypatch.setattr(T, "status", lambda *a, **k: None)
    monkeypatch.setattr(T, "submit", lambda ws, current=None, manifest=None, **k: {
        "ok": True, "post_id": 3, "acceptance": "accepted"})
    slot = _slot(ws)
    ST.freeze(ws, slot)
    envelope = BSTAT.snapshot(ws, CT.stable_content_id(ws, slot["id"]))
    assert envelope["pending"]["slot"] == slot["id"]
    assert BSTAT.code_for(envelope) == BSTAT.FOUND
    summary = BSTAT.receipt_summary(ws)
    assert summary["pending"] == slot["id"]
    assert summary["transport"]["target"] == "-100123"


def test_status_of_an_unknown_content_id_is_not_found(ws: BroadcastWorkspace, monkeypatch):
    # NAVIG answered and knows nothing: that is NOT_FOUND, not DEGRADED — the
    # difference matters to a scheduled task deciding whether to retry
    monkeypatch.setattr(T, "status", lambda *a, **k: None)
    envelope = BSTAT.snapshot(ws, "schema:demo:2099-01-01-text-n9")
    assert BSTAT.code_for(envelope) == BSTAT.NOT_FOUND


def test_status_degrades_when_navig_cannot_answer(ws: BroadcastWorkspace, monkeypatch):
    monkeypatch.setattr(T, "status", lambda *a, **k: {"degraded": "deck_required"})
    envelope = BSTAT.snapshot(ws, "schema:demo:2099-01-01-text-n9")
    assert BSTAT.code_for(envelope) == BSTAT.DEGRADED
    assert "did not answer" in envelope["warn"]


def test_calendar_marks_each_network_truthfully(ws: BroadcastWorkspace):
    slot = _slot(ws)  # kind text -> telegram only
    cell = BC.cell(ws, slot, "telegram")
    assert cell["state"] == "auto"
    assert BC.cell(ws, slot, "vk")["state"] == "skip"


def test_the_card_probe_reads_through_borders_and_colour(monkeypatch):
    """Measured live: the option list arrives inside a drawn box, so every line starts with
    `│`. A line-anchored search found none of the flags and the engine used the small card
    on a NAVIG that advertises the rich one — the network row and Edit vanished silently."""
    help_text = (
        "\x1b[1m╭─ Options " + "─" * 30 + "╮\x1b[0m\n"
        "│ --title       TEXT  [required]           │\n"
        "│ --network     TEXT  Repeatable network   │\n"
        "│ --edit        TEXT  JSON argv for Edit   │\n"
        "│ --regenerate  TEXT  JSON argv to rewrite │\n"
        "╰" + "─" * 42 + "╯\n"
    )
    monkeypatch.setattr(ST, "_run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=help_text, stderr=""))
    monkeypatch.setattr(ST, "_CARD_FLAGS", None)
    flags = ST.card_capabilities()
    assert flags["--network"] and flags["--edit"] and flags["--regenerate"]
    assert not flags["--video"], "a flag the help does not list stays off"


def test_the_card_probe_keeps_the_small_card_when_no_flag_is_listed(monkeypatch):
    small = "│ --title TEXT │ --approve TEXT │ --photo PATH │ --caption TEXT │\n"
    monkeypatch.setattr(ST, "_run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=small, stderr=""))
    monkeypatch.setattr(ST, "_CARD_FLAGS", None)
    assert not any(ST.card_capabilities().values())
