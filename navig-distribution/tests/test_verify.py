"""Roster verification: a reading proves what it read, and nothing else.

The tests here are about refusal as much as success: a TestFlight roster must not
verify an Android member, a name on a roster must not become an applicant, and a
"verified" flag must always be able to name the reading, the moment and the
platform behind it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from navig_distribution import testers as directory
from navig_distribution import verify
from navig_distribution.store import DistributionStore


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    return DistributionStore(tmp_path / "distribution.db")


def _person(store, *, telegram_id="5085123780", email="cagatay@example.com", name="Çağatay"):
    person = directory.upsert_tester(telegram_id=telegram_id, username=name,
                                     display_name=name, email=email, store=store)
    member = directory.add_membership(person["id"], "gaze", platform="android", store=store)
    return person, member


def _reading(store, entries, *, platform="android", source="play_group", taken_at=None,
             project_id="gaze"):
    return verify.record_snapshot(platform, source, entries, taken_at=taken_at,
                                  project_id=project_id, store=store)


# ── recording refuses to lie ────────────────────────────────────────────────

def test_a_testflight_roster_cannot_verify_android_memberships(store):
    with pytest.raises(verify.VerifyError, match="can only verify ios"):
        _reading(store, [{"identity": "a@example.com", "status": "opted_in"}],
                 platform="android", source="testflight")


def test_an_unknown_roster_source_is_refused(store):
    with pytest.raises(verify.VerifyError, match="unknown roster source"):
        _reading(store, [], source="a_screenshot_i_read_myself")


def test_a_status_outside_the_vocabulary_is_refused(store):
    with pytest.raises(verify.VerifyError, match="unknown roster status"):
        _reading(store, [{"identity": "a@example.com", "status": "probably"}])
    assert verify.snapshots(store=store) == []


def test_one_person_twice_in_one_reading_is_refused(store):
    with pytest.raises(verify.VerifyError, match="appears twice"):
        _reading(store, [{"identity": "a@example.com", "status": "opted_in"},
                         {"identity": "A@example.com ", "status": "removed"}])


def test_a_reading_cannot_come_from_the_future(store):
    with pytest.raises(verify.VerifyError, match="future"):
        _reading(store, [], taken_at="2999-01-01T00:00:00+00:00")


# ── recording is not verifying ──────────────────────────────────────────────

def test_recording_a_reading_changes_no_membership(store):
    person, member = _person(store)
    summary = _reading(store, [{"identity": "cagatay@example.com", "status": "opted_in"}])
    assert summary["entries"] == 1 and summary["counts"] == {"opted_in": 1}
    unchanged = directory.tester_detail(person["id"], store=store)["memberships"][0]
    assert unchanged["optin_state"] == "unknown"
    assert unchanged["id"] == member["id"]


def test_applying_a_reading_verifies_only_the_people_it_can_match(store):
    person, member = _person(store)
    summary = _reading(store, [
        {"identity": "cagatay@example.com", "status": "opted_in"},
        {"identity": "stranger@example.com", "status": "opted_in"},
    ])
    applied = verify.apply_snapshot(summary["id"], store=store)

    assert [row["identity"] for row in applied["verified"]] == ["cagatay@example.com"]
    assert applied["unmatched"] == ["stranger@example.com"]

    verified = directory.tester_detail(person["id"], store=store)["memberships"][0]
    assert verified["optin_state"] == "verified"
    history = directory.tester_detail(person["id"], store=store)["events"]
    assert history[0]["source"].startswith("play_group roster read")
    assert history[0]["evidence"]["snapshot_id"] == summary["id"]
    assert history[0]["evidence"]["platform"] == "android"


def test_a_roster_name_never_creates_an_application(store):
    person = directory.upsert_tester(email="nomember@example.com", display_name="No Member",
                                     store=store)
    summary = _reading(store, [{"identity": "nomember@example.com", "status": "opted_in"}])
    applied = verify.apply_snapshot(summary["id"], store=store)

    assert applied["verified"] == []
    assert applied["skipped"][0]["why"] == "no membership for this campaign"
    assert directory.tester_detail(person["id"], store=store)["memberships"] == []


def test_an_invited_line_moves_an_invitation_but_never_accepts_it(store):
    person, member = _person(store)
    directory.set_field(member["id"], "invitation_state", "approved", source="test", store=store)

    summary = _reading(store, [{"identity": "cagatay@example.com", "status": "invited"}])
    verify.apply_snapshot(summary["id"], store=store)

    detail = directory.tester_detail(person["id"], store=store)["memberships"][0]
    assert detail["invitation_state"] == "sent"
    assert detail["optin_state"] == "unknown"


def test_a_removed_line_never_confirms_anything(store):
    person, member = _person(store)
    summary = _reading(store, [{"identity": "cagatay@example.com", "status": "removed"}])
    applied = verify.apply_snapshot(summary["id"], store=store)

    assert applied["verified"] == []
    assert applied["skipped"][0]["why"].startswith("roster says removed")
    assert directory.tester_detail(person["id"], store=store)["memberships"][0]["optin_state"] == "unknown"


def _ago(days: float) -> str:
    """A timestamp that is always in the past, whatever the wall clock says."""
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def test_a_second_reading_keeps_the_first_one(store):
    _person(store)
    first = _reading(store, [{"identity": "cagatay@example.com", "status": "opted_in"}],
                     taken_at=_ago(2))
    second = _reading(store, [{"identity": "cagatay@example.com", "status": "opted_in"}],
                      taken_at=_ago(1))
    assert first["id"] != second["id"]
    assert [snap["id"] for snap in verify.snapshots(store=store)] == [first["id"], second["id"]]


# ── the 12-testers-14-days question ─────────────────────────────────────────

def test_continuity_is_counted_from_the_last_drop_out(store):
    _reading(store, [{"identity": "a@x.com", "status": "opted_in"},
                     {"identity": "b@x.com", "status": "opted_in"}],
             taken_at=_ago(6))
    _reading(store, [{"identity": "a@x.com", "status": "opted_in"},
                     {"identity": "b@x.com", "status": "opted_in"}],
             taken_at=_ago(4))
    _reading(store, [{"identity": "a@x.com", "status": "opted_in"},
                     {"identity": "b@x.com", "status": "removed"}],
             taken_at=_ago(2))

    streak = verify.continuity(project_id="gaze", required=2, store=store)
    assert streak["readings"] == 3
    assert streak["people"] == 1
    assert streak["floor_met"] is False
    assert streak["continuous_since"] == _ago(2)
    assert streak["breaks"][0]["lost"] == ["b@x.com"]
    assert streak["days"] == pytest.approx(2.0, abs=0.01)


def test_continuity_says_unknown_before_any_reading(store):
    streak = verify.continuity(project_id="gaze", store=store)
    assert streak["readings"] == 0
    assert streak["floor_met"] is False
    assert "nothing is verified" in streak["note"]


def test_the_floor_is_met_only_at_the_required_count(store):
    _reading(store, [{"identity": "a@x.com", "status": "opted_in"},
                     {"identity": "b@x.com", "status": "opted_in"}])
    assert verify.continuity(project_id="gaze", required=2, store=store)["floor_met"] is True
    assert verify.continuity(project_id="gaze", required=12, store=store)["floor_met"] is False


def test_a_reading_for_another_project_is_not_mixed_in(store):
    _reading(store, [{"identity": "a@x.com", "status": "opted_in"}], project_id="schema")
    assert verify.snapshots(project_id="gaze", store=store) == []
    assert verify.continuity(project_id="gaze", store=store)["readings"] == 0


# ── aggregate readings: a number proves the floor, never a person ──────────

def test_a_console_count_is_recorded_and_carries_the_floor(store):
    summary = verify.record_reading("android", "play_console_summary", people=12,
                                                 project_id="gaze", note="dashboard task")
    assert summary["aggregate"] is True and summary["people"] == 12
    streak = verify.continuity("android", project_id="gaze", required=12)
    assert streak["people"] == 12 and streak["floor_met"] is True
    assert streak["kind"] == "aggregate"


def test_an_aggregate_reading_names_nobody_and_cannot_be_applied(store):
    summary = verify.record_reading("android", "play_console_summary", people=3)
    with pytest.raises(verify.VerifyError):
        verify.apply_snapshot(summary["id"])


def test_an_aggregate_reading_refuses_a_roster_source(store):
    with pytest.raises(verify.VerifyError):
        verify.record_reading("android", "play_group", people=3)


def test_a_count_cannot_be_negative_or_come_from_the_future(store):
    with pytest.raises(verify.VerifyError):
        verify.record_reading("android", "play_console_summary", people=-1)
    with pytest.raises(verify.VerifyError):
        verify.record_reading("android", "play_console_summary", people=12,
                                           taken_at="2999-01-01T00:00:00+00:00")


def test_switching_reading_kind_restarts_the_streak(store):
    old = (datetime.now(timezone.utc) - timedelta(days=5)).replace(microsecond=0).isoformat()
    verify.record_snapshot(
        "android", "play_group",
        [{"identity": "a@x.com", "status": "opted_in"}, {"identity": "b@x.com", "status": "opted_in"}],
        project_id="gaze", taken_at=old)
    verify.record_reading("android", "play_console_summary", people=12, project_id="gaze")
    streak = verify.continuity("android", project_id="gaze", required=12)
    assert streak["people"] == 12
    assert streak["kind"] == "aggregate"
    assert any(b.get("reason") for b in streak["breaks"])
    assert streak["days"] < 0.01, "the aggregate reading starts a new streak, it does not inherit 5 days"



def test_a_lower_reading_is_reported_as_a_drop(store):
    """A drop is what resets Play's 14-day clock, so the reading has to say so."""
    roster_verification = verify
    first = roster_verification.record_reading("android", "play_console_summary", people=12,
                                               project_id="gaze", store=store)
    assert first["drop"] is None
    second = roster_verification.record_reading("android", "play_console_summary", people=9,
                                                project_id="gaze", store=store)
    assert second["drop"] == {"from": 12, "to": 9, "lost": 3}


def test_a_flat_or_rising_reading_is_not_a_drop(store):
    verify.record_reading("android", "play_console_summary", people=12, project_id="gaze", store=store)
    flat = verify.record_reading("android", "play_console_summary", people=12, project_id="gaze", store=store)
    assert flat["drop"] is None
    rising = verify.record_reading("android", "play_console_summary", people=14, project_id="gaze", store=store)
    assert rising["drop"] is None


def test_a_drop_is_measured_per_project(store):
    verify.record_reading("android", "play_console_summary", people=12, project_id="gaze", store=store)
    other = verify.record_reading("android", "play_console_summary", people=3, project_id="schema", store=store)
    assert other["drop"] is None, "schema's count is not gaze's count falling"


def test_a_drop_alert_can_reach_the_owner_but_is_never_assumed(monkeypatch):
    """A reading is recorded whether or not the alert lands: losing evidence is worse."""
    from typer.testing import CliRunner

    from navig_distribution import telegram_sync
    from navig_distribution.commands import distribution as commands_mod

    sent: list[str] = []

    async def fake_send(text, account=""):
        sent.append(text)
        return {"ok": True, "message_id": 5}

    monkeypatch.setattr(telegram_sync, "send_to_me", fake_send)
    runner = CliRunner()
    cli_app = commands_mod.distribution_app
    first = runner.invoke(cli_app, ["testers", "reading", "--people", "12", "--project", "gaze"])
    assert first.exit_code == 0, first.output
    drop = runner.invoke(cli_app, ["testers", "reading", "--people", "9", "--project", "gaze",
                                   "--notify"])
    assert drop.exit_code == 0, drop.output
    assert "the floor dropped" in drop.output
    assert len(sent) == 1 and "12 -> 9" in sent[0]

