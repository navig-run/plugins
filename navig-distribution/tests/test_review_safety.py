"""Regressions from PR review: opt-outs, consent, quotas, approvals and the queue."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from navig_distribution import seed, service, testers, vacation_send, verify
from navig_distribution import telegram_outreach as outreach
from navig_distribution import testing_center as tc
from navig_distribution.store import DistributionStore, get_store

from .test_telegram_outreach import NOW, OLD_ACCOUNT, _approved, _post
from .test_testing_center import _press, _routes
from .test_vacation_send import FakeClient, _drafted


@pytest.fixture()
def config(tmp_path):
    path = tmp_path / "telegram.json"
    cfg = outreach.load_config(path)
    outreach.add_account("owner", created_at=OLD_ACCOUNT, daily_limit=5,
                         spacing_min_minutes=0, spacing_max_minutes=0, config=cfg, path=path)
    return cfg, path


def _lead(config, handle="@someone"):
    cfg, path = config
    return outreach.add_target("schema", handle, kind="telegram_user", consent="opted_in",
                               consent_source="DM 2026-10-20", campaign_kind="testing",
                               config=cfg, path=path)


def _gate(config, lead, text="hello"):
    cfg, path = config
    draft = _approved(cfg, path, lead, text)
    return outreach.gate(draft, lead, cfg["accounts"][0], config=cfg, now=NOW)


def _blocked(report) -> set[str]:
    return {item["check"] for item in report["blockers"]}


# ── consent and opt-outs ────────────────────────────────────────────────────

@pytest.mark.parametrize("scope", ["all", "campaign", "product", "channel"])
def test_a_directory_opt_out_stops_a_consented_campaign_target(config, scope):
    lead = _lead(config)
    person = testers.upsert_tester(username="someone", source="test")
    assert _gate(config, lead)["ok"] is True
    testers.suppress(person["id"], scope=scope, reason="stop")
    assert "suppressed" in _blocked(_gate(config, lead, "again"))


def test_a_sent_invitation_is_not_consent():
    store = get_store()
    testers.upsert_tester(telegram_id="7100", username="invitee", source="test", store=store)
    person = testers.find_tester("7100", store=store)
    member = testers.add_membership(person["id"], "gaze", platform="android", store=store)
    testers.set_field(member["id"], "invitation_state", "sent", source="test", store=store)

    target = vacation_send.ensure_target(
        {"chat_id": "7100", "identity": "7100", "project_id": "gaze"}, store=store)
    assert target["consent"] == "unknown"


def test_consent_once_inferred_from_an_invitation_no_longer_passes(config):
    cfg, path = config
    lead = outreach.add_target("schema", "@invitee", kind="telegram_user", consent="opted_in",
                               consent_source=outreach.INFERRED_INVITE_CONSENT,
                               campaign_kind="testing", config=cfg, path=path)
    assert "lead_consent" in _blocked(_gate(config, lead))


# ── quotas ──────────────────────────────────────────────────────────────────

def test_one_person_a_day_does_not_mean_one_message_a_day(config):
    first, second = _lead(config, "@first"), _lead(config, "@second")
    cfg, _ = config
    cfg["posts"].append(_post(cfg, first, NOW, "earlier", account="owner"))
    report = _gate(config, second)
    assert report["ok"] is True, report["blockers"]
    assert "daily_limit" in _blocked(_gate(config, first, "more"))


def test_the_account_quota_still_binds_across_people(config):
    cfg, _ = config
    cfg["accounts"][0]["daily_limit"] = 1
    first, second = _lead(config, "@first"), _lead(config, "@second")
    cfg["posts"].append(_post(cfg, first, NOW, "earlier", account="owner"))
    assert "daily_limit" in _blocked(_gate(config, second))


# ── the approval is for the words on the card ───────────────────────────────

def _send_route(screen):
    return next(r for r in _routes(screen) if r.startswith(("md:", "send:")))


@pytest.mark.asyncio
async def test_a_reply_edited_after_the_card_was_drawn_is_not_sent(monkeypatch):
    from navig_distribution import vacation

    outreach.add_account(name="tester-account", api_id=1, api_hash="x", warmup=False,
                         session_path="session", created_at=OLD_ACCOUNT)
    row = _drafted(get_store())
    route = _send_route(tc.reply_screen(row["id"]))
    vacation.edit(row["id"], "Completely different words.")
    client = FakeClient()
    real = vacation_send.deliver
    monkeypatch.setattr(vacation_send, "deliver", lambda m, **kw: real(m, client=client, **kw))

    screen = await tc.handle(_press(route))
    assert screen.title == "Not sent" and "changed" in screen.body
    assert client.sent == []
    assert (await tc.handle(_press(_send_route(tc.reply_screen(row["id"]))))).title == "Sent"
    assert "Completely different words." in client.sent[0][1]


@pytest.mark.asyncio
async def test_a_campaign_draft_edited_after_the_card_was_drawn_is_not_approved(monkeypatch):
    cfg = outreach.load_config()
    target = outreach.add_target("schema", "@schema_chat", config=cfg)
    draft = outreach.create_draft("schema", target["id"], "the words shown", config=cfg)
    screen = tc.approval_screen(draft["id"])
    assert "the words shown" in screen.body
    route = _send_route(screen)
    cfg = outreach.load_config()
    outreach.find_draft(cfg, draft["id"])["body"] = "other words"
    outreach._write_json(outreach.config_path(), cfg)
    called = []
    monkeypatch.setattr(tc.outreach, "approve", lambda *a, **kw: called.append(a))

    screen = await tc.handle(_press(route))
    assert screen.title == "Not sent" and "changed" in screen.body
    assert called == []


# ── the floor ───────────────────────────────────────────────────────────────

def _ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()


@pytest.mark.parametrize("counts", [[(20, 12), (10, 9), (1, 12)], [(15, 9), (1, 12)]])
def test_counted_time_below_the_floor_is_not_continuity(counts):
    for days, people in counts:
        verify.record_reading("android", "play_console_summary", people=people,
                              project_id="gaze", taken_at=_ago(days))
    streak = verify.continuity("android", project_id="gaze", required=12)
    assert streak["floor_met"] is True
    assert streak["days"] == pytest.approx(1.0, abs=0.01)
    assert streak["breaks"]


# ── the publication queue ───────────────────────────────────────────────────

@pytest.fixture()
def pubs(tmp_path) -> DistributionStore:
    store = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(store)
    return store


def test_a_refused_patch_changes_nothing(pubs):
    campaign = service.create_campaign({"project_id": "schema", "name": "Launch"}, pubs)
    campaign_id = campaign["campaign"]["id"] if "campaign" in campaign else campaign["id"]
    with pytest.raises(ValueError, match="unknown channel"):
        service.update_campaign(campaign_id, {"name": "Renamed", "channel_ids": ["nope"]}, store=pubs)
    assert pubs.get_campaign(campaign_id)["name"] == "Launch"


def _queued(rows):
    """Minimal stand-ins: `publish_due` only reads the row and `publish`'s verdict."""

    class Queue:
        def list_publications(self, project_id=None, status=None):
            return rows

    return Queue()


def test_blocked_rows_do_not_starve_the_scheduled_queue(monkeypatch):
    rows = [{"id": f"p{n}", "project_id": "schema", "scheduled_for": _ago(10 - n)} for n in range(4)]
    tried: list[str] = []

    def publish(publication_id, **kw):
        tried.append(publication_id)
        status = "SCHEDULED" if publication_id in ("p0", "p1") else "SUBMITTED"
        return {"ok": status == "SUBMITTED", "publication": {"status": status}}

    monkeypatch.setattr(service, "publish", publish)
    report = service.publish_due(store=_queued(rows), limit=1)
    assert tried == ["p0", "p1", "p2"] and report["due"] == 3
