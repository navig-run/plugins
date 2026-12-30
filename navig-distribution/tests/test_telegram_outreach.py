"""Telegram outreach — the gate, the queue and the journal, with no network.

Telethon is never imported: a fake session stands in for the owner's telethon
client, and every date is injected so spacing, warmup and cooldowns are stable.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from navig_distribution import telegram_outreach as outreach

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
OLD_ACCOUNT = "2026-01-01T00:00:00Z"


class FakeChat:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id
        self.username = "testchannel"


class FakeMessage:
    def __init__(self, message_id: int, chat_id: int = -1001) -> None:
        self.id = message_id
        self.chat_id = chat_id
        self.chat = FakeChat(chat_id)


class FakeSession:
    """A sync stand-in for Telethon: send_message + get_messages."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.deleted: set[int] = set()
        self._next = 100

    def send_message(self, chat: str, text: str) -> FakeMessage:
        self._next += 1
        self.sent.append({"chat": chat, "text": text, "message_id": self._next})
        return FakeMessage(self._next)

    def get_messages(self, chat: str, ids: list[int] | None = None) -> list:
        return [None if message_id in self.deleted else FakeMessage(message_id)
                for message_id in ids or []]


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _post(config: dict, target: dict, when: datetime, body: str, *,
          account: str = "owner", status: str = "posted") -> dict:
    return {
        "id": f"post-seed-{len(config['posts'])}",
        "draft_id": "draft-seed",
        "target_id": target["id"],
        "project_id": target["project_id"],
        "account": account,
        "chat_id": -1001,
        "message_id": 1,
        "message_url": None,
        "canonical_url": outreach.canonical_url(body),
        "content_hash": outreach.content_hash(body),
        "posted_at": _iso(when),
        "status": status,
        "error": None,
    }


@pytest.fixture()
def store_path(tmp_path):
    return tmp_path / "telegram.json"


@pytest.fixture()
def config(store_path):
    cfg = outreach.load_config(store_path)
    outreach.add_account("owner", created_at=OLD_ACCOUNT, daily_limit=5,
                         spacing_min_minutes=5, spacing_max_minutes=10,
                         config=cfg, path=store_path)
    return cfg


def _account(config: dict) -> dict:
    return config["accounts"][0]


def _target(config: dict, path, **kwargs) -> dict:
    return outreach.add_target("schema", "@schema_chat", config=config, path=path, **kwargs)


def _draft(config: dict, path, target: dict, body: str = "Hello {project}") -> dict:
    return outreach.create_draft("schema", target["id"], body, config=config, path=path)


def _approved(config: dict, path, target: dict, body: str = "Hello {project}") -> dict:
    draft = _draft(config, path, target, body)
    return outreach.approve(draft["id"], config=config, path=path)


# ── config ──────────────────────────────────────────────────────────────────

def test_config_round_trip_and_defaults(tmp_path):
    path = tmp_path / "nested" / "telegram.json"
    config = outreach.load_config(path)

    assert path.exists(), "load_config creates the file with sane defaults"
    assert config["review_chat"] == "me"
    assert config["dry_run"] is False
    assert config["accounts"] == [] and config["targets"] == []

    account = outreach.add_account("owner", daily_limit=7, config=config, path=path)
    target = outreach.add_target("schema", "https://t.me/MyGroup", config=config, path=path)

    reloaded = outreach.load_config(path)
    assert reloaded["accounts"][0]["daily_limit"] == 7
    assert reloaded["accounts"][0]["created_at"] == account["created_at"]
    assert reloaded["targets"][0]["target"] == "@mygroup", "a t.me link normalises"
    assert reloaded["targets"][0]["id"] == target["id"]
    assert reloaded["targets"][0]["cooldown_days"] == 30


def test_a_corrupt_config_is_reported_and_left_untouched(tmp_path):
    path = tmp_path / "telegram.json"
    path.write_text("{ not json", encoding="utf-8")

    with pytest.raises(outreach.OutreachError, match="cannot read"):
        outreach.load_config(path)

    assert path.read_text(encoding="utf-8") == "{ not json"


def test_credentials_resolve_account_then_env(monkeypatch):
    account = outreach.resolve_credentials({"api_id": 11, "api_hash": "hash"})
    assert account == {"api_id": 11, "api_hash": "hash", "source": "account"}

    from navig.telegram import config as tg_config

    monkeypatch.setattr(tg_config, "get_api_id", lambda: None)
    monkeypatch.setattr(tg_config, "get_api_hash", lambda: None)
    monkeypatch.setenv("NAVIG_TG_API_ID", "22")
    monkeypatch.setenv("NAVIG_TG_API_HASH", "env-hash")

    resolved = outreach.resolve_credentials({})
    assert resolved["source"] == "env"
    assert resolved["api_id"] == 22


# ── variants and rendering ──────────────────────────────────────────────────

def test_variant_selection_is_deterministic_and_covers_the_set():
    variants = ["alpha {url}", "beta {url}", "gamma {url}"]

    first = outreach.select_variant(variants, "draft-stable")
    assert first == outreach.select_variant(variants, "draft-stable")
    assert first in variants
    chosen = {outreach.select_variant(variants, f"draft-{index}") for index in range(30)}
    assert chosen == set(variants), "a stable hash still spreads across the variants"
    assert outreach.select_variant([], "anything") == ""


def test_render_replaces_project_url_and_group_link():
    rendered = outreach.render(
        "{project} → {url} · {group_link}",
        {"name": "Schema", "url": "https://schema.cx/?ref=x"},
        {"target": "@schema_chat", "kind": "telegram_group"},
    )
    assert rendered == "Schema → https://schema.cx/?ref=x · https://t.me/schema_chat"
    assert outreach.render("{url}", {}, {"target": "@schema_chat"}) == "{url}", (
        "a missing value stays visible instead of becoming an empty link"
    )


# ── the gate ────────────────────────────────────────────────────────────────

def test_gate_requires_an_approved_draft(config, store_path):
    target = _target(config, store_path)
    draft = _draft(config, store_path, target)

    blocked = outreach.gate(draft, target, _account(config), config=config, now=NOW)
    assert blocked["ok"] is False
    assert any(item["check"] == "approval" for item in blocked["blockers"])

    approved = outreach.approve(draft["id"], config=config, path=store_path)
    passed = outreach.gate(approved, target, _account(config), config=config, now=NOW)
    assert passed["ok"] is True, passed["blockers"]
    assert passed["rendered"] == "Hello schema"


def test_gate_refuses_bots_and_positive_ids_for_a_group(config, store_path):
    bot = outreach.add_target("schema", "@helperbot", config=config, path=store_path)
    numeric = outreach.add_target("schema", "123456789", config=config, path=store_path)

    for target, needle in ((bot, "bot"), (numeric, "positive numeric")):
        draft = _approved(config, store_path, target, f"Hello {target['id']}")
        report = outreach.gate(draft, target, _account(config), config=config, now=NOW)
        assert report["ok"] is False
        detail = " ".join(item["detail"] for item in report["blockers"])
        assert needle in detail, (target["kind"], detail)


# ── leads: a person is not a chat ───────────────────────────────────────────

def test_a_person_without_recorded_consent_is_refused(config, store_path):
    lead = outreach.add_target("schema", "@someone", kind="telegram_user",
                               config=config, path=store_path)
    draft = _approved(config, store_path, lead, "Hello there")

    report = outreach.gate(draft, lead, _account(config), config=config, now=NOW)

    assert report["ok"] is False
    detail = " ".join(item["detail"] for item in report["blockers"])
    assert "no recorded opt-in" in detail, detail


def test_recording_an_opt_in_needs_its_evidence(config, store_path):
    with pytest.raises(outreach.OutreachError, match="evidence"):
        outreach.add_target("schema", "@someone", kind="telegram_user",
                            consent="opted_in", config=config, path=store_path)


def test_a_lead_with_a_recorded_opt_in_passes_the_gate(config, store_path):
    lead = outreach.add_target("schema", "@someone", kind="telegram_user",
                               consent="opted_in", consent_source="DM 2026-10-20 11:04",
                               campaign_kind="testing", config=config, path=store_path)
    assert lead["consent"] == "opted_in" and lead["consent_at"]
    draft = _approved(config, store_path, lead, "Here is the tester group")

    report = outreach.gate(draft, lead, _account(config), config=config, now=NOW)

    assert report["ok"] is True, report["blockers"]
    assert report["daily_limit"] == outreach.DEFAULT_LEAD_DAILY_LIMIT
    checks = {item["check"]: item for item in report["checks"]}
    assert "DM 2026-10-20 11:04" in checks["lead_consent"]["detail"]


def test_a_numeric_lead_id_is_not_an_identity(config, store_path):
    lead = outreach.add_target("schema", "123456789", kind="telegram_user",
                               consent="opted_in", consent_source="DM 2026-10-20",
                               config=config, path=store_path)
    draft = _approved(config, store_path, lead, "Hello there")

    report = outreach.gate(draft, lead, _account(config), config=config, now=NOW)

    assert any(item["check"] == "lead_identity" for item in report["blockers"])


def test_a_declined_lead_is_refused(config, store_path):
    lead = outreach.add_target("schema", "@someone", kind="telegram_user",
                               consent="declined", consent_source="asked 2026-10-20",
                               config=config, path=store_path)
    draft = _approved(config, store_path, lead, "Hello there")

    report = outreach.gate(draft, lead, _account(config), config=config, now=NOW)

    detail = " ".join(item["detail"] for item in report["blockers"])
    assert "declined" in detail, detail


def test_a_lead_gets_one_message_a_day(config, store_path):
    lead = outreach.add_target("schema", "@someone", kind="telegram_user",
                               consent="opted_in", consent_source="DM 2026-10-20",
                               config=config, path=store_path)
    config["posts"].append(_post(config, lead, NOW, "earlier today", account="owner"))
    draft = _approved(config, store_path, lead, "a second one today")

    report = outreach.gate(draft, lead, _account(config), config=config, now=NOW)

    assert report["ok"] is False
    assert any(item["check"] == "daily_limit" for item in report["blockers"])
    assert report["daily_limit"] == 1


def test_warmup_caps_a_new_account_at_two_posts_a_day(store_path):
    config = outreach.load_config(store_path)
    outreach.add_account("fresh", created_at=_iso(NOW), daily_limit=5,
                         spacing_min_minutes=0, spacing_max_minutes=0,
                         config=config, path=store_path)
    target = outreach.add_target("schema", "@fresh_chat", config=config, path=store_path)

    quota = outreach.quota_today("fresh", config=config, path=store_path, now=NOW)
    assert quota["limit"] == outreach.WARMUP_DAILY_LIMIT
    assert quota["accounts"][0]["warmup"] is True

    config["posts"].extend([
        _post(config, target, NOW, "first", account="fresh"),
        _post(config, target, NOW, "second", account="fresh"),
    ])
    draft = _approved(config, store_path, target, "third")
    report = outreach.gate(draft, target, _account(config), config=config, now=NOW)
    assert report["ok"] is False
    assert any(item["check"] == "daily_limit" for item in report["blockers"])
    assert "warmup" in " ".join(item["detail"] for item in report["blockers"])


def test_daily_limit_blocks_after_the_account_quota(config, store_path):
    _account(config)["daily_limit"] = 1
    target = _target(config, store_path)
    assert _account(config)["spacing_min_minutes"] == 5
    _account(config)["spacing_min_minutes"] = 0
    _account(config)["spacing_max_minutes"] = 0

    first = _approved(config, store_path, target, "first body")
    fake = FakeSession()
    assert outreach.post_approved(first["id"], client=fake, config=config,
                                  path=store_path, now=NOW)["ok"] is True

    second = _approved(config, store_path, target, "second body")
    report = outreach.gate(second, target, _account(config), config=config, now=NOW)
    assert report["ok"] is False
    assert any(item["check"] == "daily_limit" for item in report["blockers"])


def test_spacing_gate_is_deterministic_per_draft(config, store_path):
    target = _target(config, store_path)
    first = _approved(config, store_path, target, "first body")
    fake = FakeSession()
    outreach.post_approved(first["id"], client=fake, config=config, path=store_path, now=NOW)

    second = _approved(config, store_path, target, "second body")
    spacing = outreach.spacing_minutes(_account(config), second["id"])
    assert 5 <= spacing <= 10

    blocked = outreach.gate(second, target, _account(config), config=config,
                            now=NOW + timedelta(minutes=1))
    assert blocked["ok"] is False
    assert any(item["check"] == "spacing" for item in blocked["blockers"])

    later = NOW + timedelta(minutes=spacing + 1)
    passed = outreach.gate(second, target, _account(config), config=config, now=later)
    assert passed["ok"] is True, passed["blockers"]


def test_spacing_follows_the_chat_not_the_target_row(config, store_path):
    first_target = _target(config, store_path)
    second_target = outreach.add_target("other", "https://t.me/schema_chat",
                                        title="same chat, second project",
                                        config=config, path=store_path)
    assert second_target["id"] != first_target["id"]

    first = _approved(config, store_path, first_target, "first body")
    fake = FakeSession()
    outreach.post_approved(first["id"], client=fake, config=config, path=store_path, now=NOW)

    second = _approved(config, store_path, second_target, "second body")
    report = outreach.gate(second, second_target, _account(config), config=config,
                           now=NOW + timedelta(minutes=1))
    assert any(item["check"] == "spacing" for item in report["blockers"]), (
        "two target rows naming one chat share the spacing window"
    )


def test_duplicate_content_and_link_inside_the_cooldown(config, store_path):
    target = _target(config, store_path)
    _account(config)["spacing_min_minutes"] = 0
    _account(config)["spacing_max_minutes"] = 0
    body = "Schema is live: https://schema.cx/?ref=group"
    first = _approved(config, store_path, target, body)
    fake = FakeSession()
    outreach.post_approved(first["id"], client=fake, config=config, path=store_path, now=NOW)

    same_text = _approved(config, store_path, target, body)
    same_text_report = outreach.gate(same_text, target, _account(config),
                                     config=config, now=NOW + timedelta(days=1))
    assert any(item["check"] == "duplicate" for item in same_text_report["blockers"])

    same_link = _approved(config, store_path, target,
                          "A different sentence about https://schema.cx/?utm_source=x")
    same_link_report = outreach.gate(same_link, target, _account(config),
                                     config=config, now=NOW + timedelta(days=1))
    assert any(item["check"] == "duplicate" for item in same_link_report["blockers"])
    assert "link" in " ".join(item["detail"] for item in same_link_report["blockers"])

    after_cooldown = outreach.gate(same_text, target, _account(config), config=config,
                                   now=NOW + timedelta(days=31))
    assert not any(item["check"] == "duplicate" for item in after_cooldown["blockers"])


def test_cross_account_duplicate_guard_covers_the_same_chat_for_an_hour(config, store_path):
    outreach.add_account("second", created_at=OLD_ACCOUNT, daily_limit=5,
                         spacing_min_minutes=0, spacing_max_minutes=0,
                         config=config, path=store_path)
    target = _target(config, store_path)
    _account(config)["spacing_min_minutes"] = 0
    _account(config)["spacing_max_minutes"] = 0
    first = _approved(config, store_path, target, "first body")
    fake = FakeSession()
    outreach.post_approved(first["id"], client=fake, config=config, path=store_path, now=NOW)

    other = _approved(config, store_path, target, "second body")
    blocked = outreach.gate(other, target, config["accounts"][1], config=config,
                            now=NOW + timedelta(minutes=10))
    assert any(item["check"] == "duplicate_recent" for item in blocked["blockers"])

    clear = outreach.gate(other, target, config["accounts"][1], config=config,
                          now=NOW + timedelta(minutes=90))
    assert not any(item["check"] == "duplicate_recent" for item in clear["blockers"])


# ── review, post, verify ────────────────────────────────────────────────────

def test_send_for_review_lands_in_the_review_chat(config, store_path):
    target = _target(config, store_path)
    draft = _draft(config, store_path, target)
    fake = FakeSession()

    receipt = outreach.send_for_review(draft["id"], client=fake, config=config, path=store_path)

    assert receipt["ok"] is True
    assert fake.sent[0]["chat"] == "me"
    assert draft["id"] in fake.sent[0]["text"]
    assert "Hello schema" in fake.sent[0]["text"]
    assert outreach.find_draft(config, draft["id"])["state"] == "sent_for_review"


def test_post_records_the_journal_and_verify_detects_a_deletion(config, store_path):
    target = _target(config, store_path)
    draft = _approved(config, store_path, target)
    fake = FakeSession()

    result = outreach.post_approved(draft["id"], client=fake, config=config,
                                    path=store_path, now=NOW)

    assert result["ok"] is True and result["published"] is True
    post = result["post"]
    assert post["status"] == "posted"
    assert post["message_id"] == 101
    assert post["chat_id"] == -1001
    assert outreach.find_draft(config, draft["id"])["state"] == "posted"

    fake.deleted.add(post["message_id"])
    verified = outreach.verify_posts(client=fake, config=config, path=store_path, now=NOW)

    assert verified["checked"] == 1
    assert verified["deleted"] == 1
    assert outreach.list_posts(config=config)[0]["status"] == "deleted"


def test_dry_run_runs_the_gate_and_records_nothing(config, store_path):
    target = _target(config, store_path)
    draft = _approved(config, store_path, target)
    fake = FakeSession()
    before = store_path.read_text(encoding="utf-8")

    result = outreach.post_approved(draft["id"], client=fake, dry_run=True,
                                    config=config, path=store_path, now=NOW)

    assert result["ok"] is True and result["dry_run"] is True
    assert fake.sent == [], "a dry run must not reach the transport"
    assert result["would_send"]["text"] == "Hello schema"
    assert store_path.read_text(encoding="utf-8") == before
    assert config["posts"] == []
    assert outreach.find_draft(config, draft["id"])["state"] == "approved"


def test_a_website_target_shares_the_queue_but_needs_a_manual_record(config, store_path):
    target = outreach.add_target("schema", "https://schema.cx/submit", kind="website",
                                 title="Schema submit page", config=config, path=store_path)
    draft = _approved(config, store_path, target, "Please list Schema.")

    package = outreach.post_approved(draft["id"], config=config, path=store_path, now=NOW)
    assert package["ok"] is True and package["manual"] is True
    assert package["package"]["body"] == "Please list Schema."
    assert config["posts"] == []

    recorded = outreach.post_approved(draft["id"], url="https://schema.cx/live/schema",
                                      config=config, path=store_path,
                                      now=NOW + timedelta(minutes=5))
    assert recorded["ok"] is True
    assert config["posts"][0]["status"] == "posted"
    assert config["posts"][0]["canonical_url"] == "https://schema.cx/live/schema"


# ── status and the CLI mount ────────────────────────────────────────────────

def test_status_reports_quota_and_the_next_step(config, store_path):
    target = _target(config, store_path)
    _draft(config, store_path, target)

    data = outreach.status(config=config, path=store_path, now=NOW)

    assert data["accounts"] == 1
    assert data["targets"] == 1
    assert data["drafts_by_state"] == {"draft": 1}
    assert data["quota"][0]["remaining"] == 5
    assert "review" in data["next_step"]


def test_cli_mounts_the_telegram_sub_app():
    from typer.testing import CliRunner

    from navig_distribution.commands.distribution import distribution_app

    runner = CliRunner()
    result = runner.invoke(distribution_app, ["telegram", "--help"])

    assert result.exit_code == 0, result.output
    assert "accounts" in result.output
    assert "target-add" in result.output



def test_a_person_cannot_be_messaged_by_a_general_campaign(config, store_path):
    lead = outreach.add_target("schema", "@someone", kind="telegram_user",
                               consent="opted_in", consent_source="DM 2026-10-20 11:04",
                               config=config, path=store_path)
    draft = _approved(config, store_path, lead, "Here is the tester group")
    report = outreach.gate(draft, lead, _account(config), config=config, now=NOW)
    assert report["ok"] is False
    checks = {item["check"] for item in report["blockers"]}
    assert "campaign_kind" in checks
