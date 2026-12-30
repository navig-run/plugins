"""Delivering an approved vacation draft: the gate decides, not this module.

The tests run the real outreach store (isolated by NAVIG_DATA_DIR) and a fake
client, so the consent check, the gate and the journal all run for real while no
message ever leaves the machine.
"""

from __future__ import annotations

import pytest

from navig_distribution import telegram_outreach as outreach
from navig_distribution import testers, vacation, vacation_send
from navig_distribution.store import get_store


@pytest.fixture()
def store():
    return get_store()


@pytest.fixture()
def account():
    return outreach.add_account(name="tester-account", api_id=1, api_hash="x",
                                session_path="/tmp/session", warmup=False,
                                created_at="2020-01-01T00:00:00+00:00")


class FakeMessage:
    def __init__(self, message_id: int = 1) -> None:
        self.id = message_id


class FakeClient:
    def __init__(self) -> None:
        self.sent: list[tuple[object, str]] = []

    async def send_message(self, chat: object, text: str) -> FakeMessage:
        self.sent.append((chat, text))
        return FakeMessage(len(self.sent))


def _drafted(store, *, telegram_id: str = "7001", text: str = "How do I install it?",
             project: str = "gaze") -> dict:
    testers.upsert_tester(telegram_id=telegram_id, username="t" + telegram_id,
                          source="test", store=store)
    found = testers.find_tester(telegram_id, store=store)
    testers.add_membership(found["id"], project, platform="android", state="validated",
                           source="test", store=store)
    member = testers.tester_detail(found["id"], store=store)["memberships"][0]
    testers.set_field(member["id"], "optin_state", "self_reported", source="test", store=store)
    return vacation.intake(text, chat_id=telegram_id, identity=telegram_id,
                           sender="Tester", store=store)


def test_deliver_refuses_a_message_that_is_not_waiting(store):
    row = _drafted(store)
    vacation.mark_sent(row["id"], store=store)
    with pytest.raises(vacation_send.DeliveryRefused):
        vacation_send.deliver(row["id"], store=store)


def test_deliver_refuses_an_empty_draft(store):
    row = _drafted(store)
    store._write("UPDATE intake_messages SET draft_text = '' WHERE id = ?", (row["id"],))
    with pytest.raises(vacation_send.DeliveryRefused):
        vacation_send.deliver(row["id"], store=store)


def test_a_fresh_opt_out_beats_the_card_that_is_still_on_screen(store, account):
    row = _drafted(store)
    found = testers.find_tester("7001", store=store)
    testers.suppress(found["id"], scope="all", reason="stop", source="operator", store=store)
    with pytest.raises(vacation_send.DeliveryRefused) as err:
        vacation_send.deliver(row["id"], store=store)
    assert "opted out" in str(err.value)
    after = store._read_one("SELECT * FROM intake_messages WHERE id = ?", (row["id"],))
    assert after["state"] == "suppressed"
    assert after["answered_at"] is None


def test_deliver_sends_the_approved_words_once(store, account):
    row = _drafted(store)
    client = FakeClient()
    result = vacation_send.deliver(row["id"], store=store, client=client)
    assert result["state"] == "sent"
    assert len(client.sent) == 1
    assert row["draft_text"] in client.sent[0][1]
    after = store._read_one("SELECT * FROM intake_messages WHERE id = ?", (row["id"],))
    assert after["state"] == "answered"
    assert "posted" in (after["note"] or "")
    with pytest.raises(vacation_send.DeliveryRefused):
        vacation_send.deliver(row["id"], store=store, client=client)


def test_a_group_destination_is_not_a_person(store, account):
    row = _drafted(store)
    outreach.add_target("gaze", "7001", kind="telegram_group", consent="opted_in",
                        consent_source="test")
    with pytest.raises(vacation_send.DeliveryRefused) as err:
        vacation_send.deliver(row["id"], store=store, client=FakeClient())
    assert "not a person" in str(err.value)


def test_consent_comes_from_the_directory(store):
    row = _drafted(store)
    target = vacation_send.ensure_target(row, store=store)
    assert target["kind"] == "telegram_user"
    assert target["consent"] == "opted_in"


def test_a_stranger_gets_an_unknown_consent_target_and_the_gate_refuses(store, account):
    row = vacation.intake("hello?", chat_id="8888", sender="Stranger", store=store)
    target = vacation_send.ensure_target(row, store=store)
    assert target["consent"] == "unknown"
    with pytest.raises(vacation_send.DeliveryRefused):
        vacation_send.deliver(row["id"], store=store, client=FakeClient())



def test_the_edited_words_are_the_ones_that_leave(store, account):
    row = _drafted(store)
    edited = "Short answer: join the group, then tap Become a tester."
    vacation.edit(row["id"], edited, store=store)
    client = FakeClient()
    vacation_send.deliver(row["id"], store=store, client=client)
    assert len(client.sent) == 1
    assert edited in client.sent[0][1]
    assert "Two steps" not in client.sent[0][1]


def test_only_a_person_may_authorise_a_send(store):
    row = _drafted(store)
    for automated in ("scheduler", "auto", "retry worker", "", "agent"):
        with pytest.raises(vacation_send.DeliveryRefused):
            vacation_send.deliver(row["id"], by=automated, store=store)
    after = store._read_one("SELECT state FROM intake_messages WHERE id = ?", (row["id"],))
    assert after["state"] == "drafted", "a refused approval must not consume the draft"


def test_an_owner_press_is_accept_arr(store, account):
    row = _drafted(store)
    client = FakeClient()
    assert vacation_send.deliver(row["id"], by="operator", store=store, client=client)["state"] == "sent"
    assert len(client.sent) == 1


def test_a_target_from_before_the_rule_earns_the_kind_back(store, account):
    row = _drafted(store)
    legacy = outreach.add_target("gaze", "7001", kind="telegram_user",
                                 consent="opted_in", consent_source="DM 2026-10-20",
                                 config=None)
    assert not legacy.get("campaign_kind"), "a target without the kind is what we must repair"
    target = vacation_send.ensure_target(row, store=store)
    assert target["campaign_kind"] == "testing"
    assert target["consent"] == "opted_in", "the consent it already had is preserved"
    assert target["consent_source"] == "DM 2026-10-20"


def test_a_second_press_reuses_the_draft_and_re_approves_the_new_words(store, account, monkeypatch):
    """The first press may be refused by the gate; the retry must not create a twin."""
    from navig_distribution import telegram_outreach as outreach

    row = _drafted(store)
    real_post = outreach.post_approved
    state = {"refuse": True}

    def flaky(*args, **kwargs):
        if state["refuse"]:
            return {"ok": False, "blocked": True, "error": "daily limit"}
        return real_post(*args, **kwargs)

    monkeypatch.setattr(outreach, "post_approved", flaky)
    with pytest.raises(vacation_send.DeliveryRefused):
        vacation_send.deliver(row["id"], by="telegram card")
    state["refuse"] = False

    vacation.edit(row["id"], "The edited words, again.", store=store)
    client = FakeClient()
    result = vacation_send.deliver(row["id"], by="telegram card", client=client)
    assert result["state"] == "sent"
    assert len(client.sent) == 1
    assert "The edited words, again." in client.sent[0][1]
    drafts = [d for d in outreach.load_config().get("drafts") or []
              if d.get("id") == f"vac-{row['id']}"]
    assert len(drafts) == 1, "one message, one draft row - no twin after a retry"



def test_a_caller_must_name_the_recipient_it_means(store, account):
    """A script that walks the queue can address the wrong person; a mismatch refuses."""
    row = _drafted(store)
    client = FakeClient()
    with pytest.raises(vacation_send.DeliveryRefused):
        vacation_send.deliver(row["id"], by="operator", expect_chat_id="999999",
                              store=store, client=client)
    assert client.sent == []
    after = store._read_one("SELECT state FROM intake_messages WHERE id = ?", (row["id"],))
    assert after["state"] == "drafted", "a refused recipient leaves the draft untouched"

    result = vacation_send.deliver(row["id"], by="operator",
                                   expect_chat_id=str(row["chat_id"]), store=store, client=client)
    assert result["state"] == "sent" and len(client.sent) == 1
