"""Scheduled posts — handed to Telegram's own scheduler, judged at the time they go out."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from navig_distribution import telegram_outreach as outreach

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
OLD_ACCOUNT = "2026-01-01T00:00:00Z"


class FakeMessage:
    def __init__(self, message_id: int, chat_id: int = -1001) -> None:
        self.id = message_id
        self.chat_id = chat_id
        self.chat = None


class SchedulingSession:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self._next = 500

    def send_message(self, chat, text, schedule=None):
        self._next += 1
        self.sent.append({"chat": chat, "text": text, "schedule": schedule})
        return FakeMessage(self._next)

    def get_messages(self, chat, ids=None):
        return [None for _ in ids or []]


@pytest.fixture()
def store(tmp_path):
    path = tmp_path / "telegram.json"
    cfg = outreach.load_config(path)
    outreach.add_account("owner", created_at=OLD_ACCOUNT, daily_limit=5,
                         spacing_min_minutes=5, spacing_max_minutes=10,
                         config=cfg, path=path)
    target = outreach.add_target("schema", "@schema_chat", config=cfg, path=path)
    return cfg, path, target


def _approved(cfg, path, target, body):
    draft = outreach.create_draft("schema", target["id"], body, config=cfg, path=path)
    return outreach.approve(draft["id"], config=cfg, path=path)


def test_a_scheduled_post_reaches_telegram_with_its_time_and_is_journalled_then(store):
    cfg, path, target = store
    draft = _approved(cfg, path, target, "Which city is yours?")
    when = NOW + timedelta(days=2)
    fake = SchedulingSession()

    result = outreach.post_approved(draft["id"], client=fake, config=cfg, path=path,
                                    now=NOW, schedule=when)

    assert result["ok"] is True and result["scheduled"] is True
    assert result["published"] is False
    assert fake.sent[0]["schedule"] == when
    post = result["post"]
    assert post["posted_at"] == "2026-10-22T12:00:00Z"
    assert post["scheduled"] is True and post["scheduled_message_id"] == 501
    assert post["message_id"] is None, "a scheduled message gets a new id when it goes out"


def test_the_gate_judges_a_scheduled_post_at_its_own_time(store):
    cfg, path, target = store
    fake = SchedulingSession()
    first = _approved(cfg, path, target, "First question")
    second = _approved(cfg, path, target, "Second question")
    when = NOW + timedelta(days=1)

    assert outreach.post_approved(first["id"], client=fake, config=cfg, path=path,
                                  now=NOW, schedule=when)["ok"]
    too_close = outreach.post_approved(second["id"], client=fake, config=cfg, path=path,
                                       now=NOW, schedule=when + timedelta(minutes=1))

    assert too_close["ok"] is False and too_close["blocked"] is True
    assert any(b["check"] == "spacing" for b in too_close["gate"]["blockers"])
    assert len(fake.sent) == 1

    later = outreach.post_approved(second["id"], client=fake, config=cfg, path=path,
                                   now=NOW, schedule=when + timedelta(days=1))
    assert later["ok"] is True


def test_verify_skips_a_scheduled_post_instead_of_calling_it_deleted(store):
    cfg, path, target = store
    fake = SchedulingSession()
    draft = _approved(cfg, path, target, "Which city is yours?")
    outreach.post_approved(draft["id"], client=fake, config=cfg, path=path,
                           now=NOW, schedule=NOW + timedelta(days=1))

    verified = outreach.verify_posts(client=fake, config=cfg, path=path, now=NOW)

    assert verified["deleted"] == 0
    assert outreach.list_posts(config=cfg)[0]["status"] == "posted"


@pytest.mark.parametrize("when, message", [
    (NOW - timedelta(minutes=5), "not in the future"),
    (NOW + timedelta(seconds=30), "not in the future"),
    (NOW + timedelta(days=400), "365 days"),
    ("next tuesday", "not a date"),
])
def test_an_impossible_schedule_is_refused_before_anything_is_sent(store, when, message):
    cfg, path, target = store
    fake = SchedulingSession()
    draft = _approved(cfg, path, target, "Which city is yours?")

    with pytest.raises(outreach.OutreachError, match=message):
        outreach.post_approved(draft["id"], client=fake, config=cfg, path=path,
                               now=NOW, schedule=when)
    assert fake.sent == []


def test_a_dry_run_shows_the_scheduled_time_and_sends_nothing(store):
    cfg, path, target = store
    fake = SchedulingSession()
    draft = _approved(cfg, path, target, "Which city is yours?")

    result = outreach.post_approved(draft["id"], client=fake, config=cfg, path=path,
                                    now=NOW, schedule="2026-10-21T09:30:00+02:00", dry_run=True)

    assert result["ok"] is True and fake.sent == []
    assert result["would_send"]["scheduled_for"] == "2026-10-21T07:30:00Z"


def test_a_website_target_cannot_be_scheduled(store):
    cfg, path, _ = store
    site = outreach.add_target("schema", "https://schema.cx/submit", kind="website",
                               config=cfg, path=path)
    draft = _approved(cfg, path, site, "Schema")

    result = outreach.post_approved(draft["id"], config=cfg, path=path, now=NOW,
                                    schedule=NOW + timedelta(days=1))

    assert result["ok"] is False and "only a Telegram chat" in result["error"]
