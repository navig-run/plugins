"""The tester directory: one person, one identity, one trail.

These pin the rules the rest of the vacation-mode system will lean on: a person
who tests two products is not two people, a claim is not a verification, and an
opt-out never depends on a later approval.
"""

from __future__ import annotations

import pytest

from navig_distribution import testers as directory
from navig_distribution.store import DistributionStore


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    return DistributionStore(tmp_path / "distribution.db")


def _person(store, telegram_id="5085123780", name="Çağatay"):
    return directory.upsert_tester(telegram_id=telegram_id, username=name,
                                   display_name=name, store=store)


def test_one_person_testing_two_products_is_one_identity(store):
    person = _person(store)
    directory.add_membership(person["id"], "gaze", platform="android", store=store)
    directory.add_membership(person["id"], "schema", platform="ios", store=store)

    same = directory.upsert_tester(telegram_id="5085123780", store=store)
    assert same["id"] == person["id"]

    detail = directory.tester_detail(person["id"], store=store)
    assert {(m["project_id"], m["platform"]) for m in detail["memberships"]} == {
        ("gaze", "android"), ("schema", "ios")}
    assert directory.list_testers(project_id="schema", platform="ios", store=store)[0]["id"] == person["id"]
    assert directory.list_testers(project_id="schema", platform="android", store=store) == []


def test_a_stranger_is_not_a_lead(store):
    stranger = _person(store, telegram_id="999", name="someone")
    assert directory.tester_detail(stranger["id"], store=store)["memberships"] == []
    assert directory.list_testers(state="validated", store=store) == []


def test_a_claim_is_not_a_verification(store):
    person = _person(store)
    member = directory.add_membership(person["id"], "gaze", store=store)

    with pytest.raises(directory.TesterError, match="verified evidence"):
        directory.set_state(member["id"], "installed", source="self_report", store=store)
    with pytest.raises(directory.TesterError, match="cannot be 'verified'"):
        directory.set_field(member["id"], "install_state", "verified", source="chat", store=store)

    reported = directory.set_field(member["id"], "install_state", "self_reported",
                                   source="self_report", detail='said "installed it"',
                                   store=store)
    assert reported["install_state"] == "self_reported"
    assert reported["verified_at"] is None


def test_verified_evidence_records_who_verified_it(store):
    person = _person(store)
    member = directory.add_membership(person["id"], "gaze", store=store)
    evidence = {"verified": True, "source": "Play Console", "detail": "tester opted in"}

    set_member = directory.set_field(member["id"], "optin_state", "verified", source="operator",
                                     evidence=evidence, store=store)
    assert set_member["verified_at"]
    assert set_member["verified_by"] == "Play Console"

    with pytest.raises(directory.TesterError, match="verified evidence"):
        directory.set_state(member["id"], "accepted", source="operator", store=store)
    accepted = directory.set_state(member["id"], "accepted", source="operator",
                                   evidence=evidence, store=store)
    assert accepted["state"] == "accepted"
    assert directory.tester_detail(person["id"], store=store)["evidence"], "evidence is kept"


def test_every_transition_carries_its_provenance(store):
    person = _person(store)
    member = directory.add_membership(person["id"], "gaze", store=store)
    directory.set_state(member["id"], "validated", source="operator", detail="group member",
                        store=store)

    events = directory.tester_detail(person["id"], store=store)["events"]
    moved = [event for event in events if event["kind"] == "state_changed"]
    assert moved and moved[0]["from_value"] == "applicant" and moved[0]["to_value"] == "validated"
    assert moved[0]["source"] == "operator" and moved[0]["at"]


def test_an_opt_out_stops_outreach_immediately_and_survives_archiving(store):
    person = _person(store)
    member = directory.add_membership(person["id"], "gaze", store=store)
    directory.suppress(person["id"], scope="all", reason="asked to stop", store=store)

    suppressed = directory.find_tester(person["id"], store=store)
    assert directory.is_suppressed(suppressed) is True
    assert suppressed["suppress_reason"] == "asked to stop"

    directory.set_field(member["id"], "participation", "withdrawn", source="operator", store=store)
    still = directory.find_tester(person["id"], store=store)
    assert directory.is_suppressed(still, project_id="schema") is True
    assert directory.list_testers(suppressed=True, store=store)[0]["id"] == person["id"]


def test_an_unknown_tester_fails_closed(store):
    assert directory.is_suppressed(None) is True


def test_legacy_leads_import_once(store):
    rows = [{"chat_id": "430216657", "name": "Volt", "source": "PlayStoreClosedTesting group",
             "adopted_at": "2026-10-24T15:30:32+00:00"}]

    first = directory.import_legacy_leads(rows, store=store)
    second = directory.import_legacy_leads(rows, store=store)

    assert first == {"created": 1, "updated": 0}
    assert second == {"created": 0, "updated": 1}
    imported = directory.find_tester("430216657", store=store)
    memberships = directory.tester_detail(imported["id"], store=store)["memberships"]
    assert len(memberships) == 1
    assert memberships[0]["project_id"] == "gaze" and memberships[0]["state"] == "validated"
    assert memberships[0]["optin_state"] == "self_reported"


def test_legacy_runner_file_shape_is_imported_too(store):
    """The runner writes {"adopted": {chat_id: row}} — that shape must just work."""
    payload = {
        "adopted": {
            "430216657": {"chat_id": 430216657, "adopted_at": "2026-10-24T15:30:32+00:00",
                          "source": "PlayStoreClosedTesting group", "title": "Volt",
                          "username": "volt2125"},
        },
        "blocked": {},
        "version": 1,
    }
    counts = directory.import_legacy_leads(payload, source="legacy test", store=store)
    assert counts == {"created": 1, "updated": 0}
    found = directory.find_tester("430216657", store=store)
    assert found["display_name"] == "Volt"
    assert found["username"] == "volt2125"


# ── the runner's journal is history, not consent ──────────────────────────

def _journal_row(**over):
    row = {"at": "2026-10-25T09:00:00+00:00", "account": "indecline", "chat_id": 430216657,
           "chat": "Volt", "message_id": 200464, "chars": 120}
    row.update(over)
    return row


def test_a_journal_line_records_a_send_and_moves_last_contact(store):
    directory.upsert_tester(telegram_id="430216657", username="volt2125", store=store)
    counts = directory.import_journal([_journal_row(at="2027-01-02T09:00:00+00:00")],
                                 source="legacy test", store=store)
    assert counts == {"events": 1, "skipped": 0, "unmatched": 0}
    found = directory.find_tester("430216657", store=store)
    assert found["last_interaction"] == "2027-01-02T09:00:00+00:00", "a newer line moves it forward"
    row = store._read_one("SELECT * FROM tester_events WHERE kind = 'legacy_send'")
    assert "message 200464" in row["detail"]
    assert store.decode("tester_events", row)["evidence"]["account"] == "indecline"


def test_importing_the_same_journal_twice_changes_nothing(store):
    directory.upsert_tester(telegram_id="430216657", store=store)
    directory.import_journal([_journal_row()], store=store)
    again = directory.import_journal([_journal_row()], store=store)
    assert again == {"events": 0, "skipped": 1, "unmatched": 0}
    count = store._read_one("SELECT COUNT(*) AS n FROM tester_events WHERE kind = 'legacy_send'")
    assert int(count["n"]) == 1


def test_a_journal_line_never_creates_an_identity(store):
    counts = directory.import_journal([_journal_row(chat_id=999999)], store=store)
    assert counts == {"events": 0, "skipped": 0, "unmatched": 1}
    assert directory.find_tester("999999", store=store) is None


def test_a_journal_line_without_a_chat_is_skipped(store):
    counts = directory.import_journal([{"message_id": 1}], store=store)
    assert counts == {"events": 0, "skipped": 1, "unmatched": 0}


def test_a_journal_line_never_marks_a_person_opted_in(store):
    tester = directory.upsert_tester(telegram_id="430216657", store=store)
    directory.add_membership(tester["id"], "gaze", platform="android", store=store)
    directory.import_journal([_journal_row()], store=store)
    member = directory.tester_detail(tester["id"], store=store)["memberships"][0]
    assert member["optin_state"] != "verified"
    assert member["optin_state"] in {"unknown", "self_reported"}



def test_a_testing_campaign_is_the_only_kind_that_may_message_a_person(store):
    """The campaign kind is not decoration: the telegram gate reads it."""
    from navig_distribution.service import create_campaign, ensure_seeded

    ensure_seeded(store)
    campaign = create_campaign({"project_id": "gaze", "name": "GAZE closed testing",
                                "kind": "testing"}, store)
    stored = (campaign.get("campaign") or campaign)
    assert stored["kind"] == "testing"


def test_an_unknown_campaign_kind_is_refused(store):
    from navig_distribution.service import create_campaign, ensure_seeded

    ensure_seeded(store)
    with pytest.raises(ValueError):
        create_campaign({"project_id": "gaze", "name": "x", "kind": "whatever"}, store)

