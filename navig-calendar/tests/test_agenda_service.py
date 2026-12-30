"""The calendar service: import, re-import, undo, the overlay, and who may see what."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from conftest import OWNER, calendar_text, import_bytes, vevent, year_calendar

YEAR = (date(2026, 12, 1), date(2027, 12, 31))


def _one(uid="g@x", title="Ship the report", day="20270104", **kw):
    end = (datetime.strptime(day, "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d")
    return vevent(uid, title, start=day, end=end, **kw)


# ── import ───────────────────────────────────────────────────────────────────


def test_preview_writes_nothing_and_says_what_commit_would_do(cal):
    preview = cal.preview_import(OWNER, year_calendar("work"), "Work-2027.ics")

    assert preview["counts"]["new"] == 121 and preview["counts"]["all_day"] == 121
    assert preview["span"] == {"first": "2026-12-19", "last": "2027-12-28"}
    assert preview["target"] == {"calendar_id": None, "name": "Работа 2027 — синтетика", "reason": "new", "actionable": None}
    assert cal.calendars(OWNER) == []  # nothing written
    assert cal.occurrences(OWNER, *YEAR) == []


def test_the_year_imports_as_two_calendars_with_every_entry_on_its_own_day(cal):
    import_bytes(cal, year_calendar("work"), "Work-2027.ics")
    import_bytes(cal, year_calendar("life"), "Life-2027.ics")

    items = cal.occurrences(OWNER, *YEAR)
    assert len(items) == 240
    assert len({i["key"] for i in items}) == 240
    assert sorted(c["events"] for c in cal.calendars(OWNER)) == [119, 121]
    assert all(i["all_day"] and i["start"] is None and i["date"] == i["end_date"] for i in items)
    assert (items[0]["date"], items[-1]["date"]) == ("2026-12-19", "2027-12-31")
    assert all(i["private"] and i["transparent"] for i in items)


def test_importing_the_same_file_twice_changes_nothing(cal):
    data = year_calendar("work")
    import_bytes(cal, data, "Work-2027.ics")

    preview, batch = import_bytes(cal, data, "Work-2027.ics")

    assert preview["identical"] is True
    assert (preview["counts"]["new"], preview["counts"]["updated"], preview["counts"]["unchanged"]) == (0, 0, 121)
    assert batch["counts"]["new"] == 0
    assert len(cal.occurrences(OWNER, *YEAR)) == 121
    assert len(cal.calendars(OWNER)) == 1


def test_a_renamed_copy_is_recognised_and_mapped_to_the_same_calendar(cal):
    data = year_calendar("life")
    _, first = import_bytes(cal, data, "Life-2027.ics")

    preview = cal.preview_import(OWNER, data, "plans (final copy).ics")

    assert preview["target"]["reason"] == "identical_file"
    assert preview["target"]["calendar_id"] == first["calendar_id"]


def test_a_re_export_with_a_changed_entry_updates_it_and_keeps_the_users_progress(cal):
    import_bytes(cal, calendar_text("Work", [_one(description="draft one")]), "work.ics")
    (item,) = cal.occurrences(OWNER, *YEAR)
    cal.act(OWNER, item["key"], "started", surface="os")
    cal.act(OWNER, item["key"], "note", surface="os", value="half way")

    preview, batch = import_bytes(cal, calendar_text("Work", [_one(description="draft two, now longer")]), "work-v2.ics")

    assert preview["target"]["reason"] == "same_entries"
    assert batch["counts"] == {"new": 0, "updated": 1, "unchanged": 0, "removed": 0, "total": 1}
    (after,) = cal.occurrences(OWNER, *YEAR)
    assert after["key"] == item["key"]  # same occurrence, same identity
    assert after["description"] == "draft two, now longer"
    assert (after["status"], after["note"]) == ("started", "half way")
    assert after["source_rev"] == 2


def test_entries_missing_from_a_new_file_are_proposed_never_silently_deleted(cal):
    import_bytes(cal, calendar_text("Work", [_one("a@x", "Keep", "20270104"), _one("b@x", "Gone from file", "20270105")]), "w.ics")

    preview = cal.preview_import(OWNER, calendar_text("Work", [_one("a@x", "Keep", "20270104")]), "w2.ics")
    cal.commit_import(OWNER, preview["token"])

    assert preview["removals"] == [{"title": "Gone from file", "date": "2027-01-05"}]
    assert [i["title"] for i in cal.occurrences(OWNER, *YEAR)] == ["Keep", "Gone from file"]

    again = cal.preview_import(OWNER, calendar_text("Work", [_one("a@x", "Keep", "20270104")]), "w3.ics")
    cal.commit_import(OWNER, again["token"], remove_missing=True)
    assert [i["title"] for i in cal.occurrences(OWNER, *YEAR)] == ["Keep"]


def test_the_same_uid_in_two_sources_is_two_entries(cal):
    import_bytes(cal, calendar_text("Work", [_one("same@x", "At work")]), "work.ics", calendar_id="new")
    import_bytes(cal, calendar_text("Life", [_one("same@x", "At home")]), "life.ics", calendar_id="new")

    items = cal.occurrences(OWNER, *YEAR)
    assert sorted(i["title"] for i in items) == ["At home", "At work"]
    assert len({i["calendar_id"] for i in items}) == 2


def test_a_file_that_cannot_be_read_leaves_the_previous_data_untouched(cal):
    import_bytes(cal, year_calendar("work"), "Work-2027.ics")

    with pytest.raises(cal.CalendarError):
        cal.preview_import(OWNER, b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nthis is not finished", "broken.ics")

    assert len(cal.occurrences(OWNER, *YEAR)) == 121


def test_a_failure_in_the_middle_of_a_commit_writes_no_row_at_all(cal, monkeypatch):
    from navig_calendar import store as store_mod

    preview = cal.preview_import(OWNER, year_calendar("work"), "Work-2027.ics")
    real = store_mod.CalendarStore.insert_event
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 60:
            raise RuntimeError("disk full")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(store_mod.CalendarStore, "insert_event", flaky)
    with pytest.raises(RuntimeError):
        cal.commit_import(OWNER, preview["token"])

    assert cal.calendars(OWNER) == []  # not 59 rows and a calendar: nothing
    assert cal.occurrences(OWNER, *YEAR) == []


def test_committing_the_same_preview_twice_imports_once(cal):
    preview = cal.preview_import(OWNER, year_calendar("life"), "Life-2027.ics")

    first = cal.commit_import(OWNER, preview["token"])
    second = cal.commit_import(OWNER, preview["token"])  # a double tap, a retried request

    assert first["batch_id"] == second["batch_id"]
    assert len(cal.occurrences(OWNER, *YEAR)) == 119


def test_undo_removes_only_that_import(cal):
    import_bytes(cal, year_calendar("work"), "Work-2027.ics")
    _, life = import_bytes(cal, year_calendar("life"), "Life-2027.ics")

    cal.rollback_import(OWNER, life["batch_id"])

    assert len(cal.occurrences(OWNER, *YEAR)) == 121
    assert [c["events"] for c in cal.calendars(OWNER)] == [121]


def test_undo_of_an_update_restores_the_previous_content(cal):
    import_bytes(cal, calendar_text("Work", [_one(description="original")]), "w.ics")
    _, second = import_bytes(cal, calendar_text("Work", [_one(description="edited"), _one("n@x", "Added", "20270106")]), "w2.ics")

    cal.rollback_import(OWNER, second["batch_id"])

    (only,) = cal.occurrences(OWNER, *YEAR)
    assert only["description"] == "original"


def test_an_older_import_cannot_be_undone_under_a_newer_one(cal):
    _, first = import_bytes(cal, calendar_text("Work", [_one(description="one")]), "w.ics")
    import_bytes(cal, calendar_text("Work", [_one(description="two")]), "w2.ics")

    with pytest.raises(cal.Conflict):
        cal.rollback_import(OWNER, first["batch_id"])


def test_reimporting_after_undo_brings_back_the_same_occurrence_and_its_status(cal):
    data = calendar_text("Work", [_one()])
    _, batch = import_bytes(cal, data, "w.ics")
    (item,) = cal.occurrences(OWNER, *YEAR)
    cal.act(OWNER, item["key"], "done", surface="os")
    cal.rollback_import(OWNER, batch["batch_id"])
    assert cal.occurrences(OWNER, *YEAR) == []

    import_bytes(cal, data, "w.ics")

    (back,) = cal.occurrences(OWNER, *YEAR)
    assert (back["key"], back["status"]) == (item["key"], "done")


def test_everything_survives_a_restart(cal):
    from navig_calendar import store

    import_bytes(cal, year_calendar("work"), "Work-2027.ics")
    key = cal.occurrences(OWNER, *YEAR)[5]["key"]
    cal.act(OWNER, key, "partial", surface="telegram", value="first half")

    store.reset_store()  # the process went away; a new one opens the same file
    import_bytes(cal, year_calendar("work"), "Work-2027.ics")

    items = cal.occurrences(OWNER, *YEAR)
    assert len(items) == 121
    assert next(i for i in items if i["key"] == key)["progress"] == "first half"


# ── the overlay ──────────────────────────────────────────────────────────────


@pytest.fixture
def goal(cal):
    import_bytes(cal, calendar_text("Work", [_one(description="Open a clean profile. Repeat with the key.")]), "w.ics")
    return cal.occurrences(OWNER, *YEAR)[0]


def test_an_action_never_rewrites_the_read_only_source(cal, goal):
    from navig_calendar.store import get_store

    before = get_store().get_event(OWNER, goal["event_id"])
    cal.act(OWNER, goal["key"], "done", surface="os")
    cal.act(OWNER, goal["key"], "move", surface="os", value="2027-02-01")

    after = get_store().get_event(OWNER, goal["event_id"])
    assert {k: after[k] for k in ("start", "end", "title", "description", "content_hash", "source_rev")} == {
        k: before[k] for k in ("start", "end", "title", "description", "content_hash", "source_rev")
    }
    with pytest.raises(cal.Forbidden):
        cal.update_event(OWNER, goal["event_id"], {"title": "renamed"})


def test_snooze_and_move_are_different_things(cal, goal, clock):
    clock.set(datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc))

    snoozed = cal.act(OWNER, goal["key"], "snooze", surface="telegram", value=30)
    assert snoozed["date"] == "2027-01-04" and snoozed["postponed"] == 0
    assert snoozed["snoozed_until"] == "2027-01-04T09:30:00Z"

    moved = cal.act(OWNER, goal["key"], "move", surface="telegram", value="tomorrow")
    assert (moved["date"], moved["moved_from"], moved["postponed"]) == ("2027-01-05", "2027-01-04", 1)
    assert moved["snoozed_until"] is None
    assert cal.day(OWNER, date(2027, 1, 4)) == []
    assert [i["key"] for i in cal.day(OWNER, date(2027, 1, 5))] == [goal["key"]]


def test_two_surfaces_editing_at_once_one_wins_and_the_other_is_told(cal, goal):
    seen_by_both = goal["revision"]

    cal.act(OWNER, goal["key"], "started", surface="os", expected_revision=seen_by_both)
    with pytest.raises(cal.Conflict) as caught:
        cal.act(OWNER, goal["key"], "skip", surface="telegram", expected_revision=seen_by_both)

    assert caught.value.current["status"] == "started"
    assert cal.occurrence(OWNER, goal["key"], detail=False)["status"] == "started"


def test_done_clears_a_pending_snooze_and_history_records_every_surface(cal, goal):
    cal.act(OWNER, goal["key"], "snooze", surface="telegram", value=30)
    done = cal.act(OWNER, goal["key"], "done", surface="os")

    assert done["snoozed_until"] is None
    trail = [(h["surface"], h["action"]) for h in cal.occurrence(OWNER, goal["key"])["history"]]
    assert trail == [("os", "done"), ("telegram", "snooze")]


def test_a_result_and_a_blocker_are_stored_apart(cal, goal):
    cal.act(OWNER, goal["key"], "progress", surface="telegram", value="both logins checked")
    item = cal.act(OWNER, goal["key"], "blocked", surface="telegram", value="the keyed login errors")

    assert (item["status"], item["progress"], item["blocker"]) == ("blocked", "both logins checked", "the keyed login errors")


def test_local_entries_can_be_created_edited_and_deleted(cal):
    created = cal.create_event(OWNER, {"title": "Dentist", "start": "2027-01-06T10:30", "end": "2027-01-06T11:00"}, idempotency_key="k1")
    again = cal.create_event(OWNER, {"title": "Dentist", "start": "2027-01-06T10:30"}, idempotency_key="k1")

    assert again["key"] == created["key"]  # a retried request did not make a second one
    assert created["start"] == "2027-01-06T10:30:00+01:00" and created["read_only"] is False
    edited = cal.update_event(OWNER, created["key"], {"title": "Dentist (moved)", "start": "2027-01-07T09:00"})
    assert (edited["title"], edited["date"]) == ("Dentist (moved)", "2027-01-07")
    cal.delete_event(OWNER, created["key"])
    assert cal.occurrences(OWNER, *YEAR) == []


def test_a_midnight_meeting_stays_at_midnight_and_an_all_day_entry_has_no_time(cal):
    events = [
        vevent("m@x", "Deploy window", start="20270105T000000", end="20270105T003000", all_day=False, tzid="Europe/Paris"),
        _one("d@x", "Plan the week", "20270105"),
    ]
    import_bytes(cal, calendar_text("Work", events), "w.ics")

    by_title = {i["title"]: i for i in cal.day(OWNER, date(2027, 1, 5))}
    assert by_title["Deploy window"]["start"] == "2027-01-05T00:00:00+01:00"
    assert by_title["Deploy window"]["all_day"] is False
    assert by_title["Plan the week"]["all_day"] is True and by_title["Plan the week"]["start"] is None


def test_a_brain_in_another_zone_does_not_move_an_all_day_entry(cal):
    import_bytes(cal, calendar_text("Life", [_one(day="20270104")]), "l.ics")

    for zone in ("UTC", "Pacific/Auckland", "America/Los_Angeles"):
        cal.set_prefs(OWNER, {"timezone": zone})
        assert [i["date"] for i in cal.occurrences(OWNER, *YEAR)] == ["2027-01-04"], zone


def test_a_timed_entry_lands_on_the_users_local_day(cal):
    late = vevent("t@x", "Call", start="20270104T233000", end="20270105T003000", all_day=False, tzid="America/New_York")
    import_bytes(cal, calendar_text("Work", [late]), "w.ics")

    (item,) = cal.occurrences(OWNER, *YEAR)
    assert item["date"] == "2027-01-05" and item["start"] == "2027-01-05T05:30:00+01:00"


def test_a_series_with_an_exception_and_a_cancellation(cal):
    series = vevent(
        "s@x", "Standup", start="20270104T090000", end="20270104T091500", all_day=False, tzid="Europe/Paris",
        extra=("RRULE:FREQ=DAILY;COUNT=5",),
    )
    moved = vevent(
        "s@x", "Standup (late)", start="20270105T110000", end="20270105T111500", all_day=False, tzid="Europe/Paris",
        extra=("RECURRENCE-ID;TZID=Europe/Paris:20270105T090000",),
    )
    cancelled = vevent(
        "s@x", "Standup", start="20270106T090000", all_day=False, tzid="Europe/Paris",
        extra=("RECURRENCE-ID;TZID=Europe/Paris:20270106T090000", "STATUS:CANCELLED"),
    )
    import_bytes(cal, calendar_text("Work", [series, moved, cancelled]), "w.ics")

    items = cal.occurrences(OWNER, date(2027, 1, 4), date(2027, 1, 10))
    assert [(i["date"], i["start"][11:16], i["title"]) for i in items] == [
        ("2027-01-04", "09:00", "Standup"),
        ("2027-01-05", "11:00", "Standup (late)"),
        ("2027-01-07", "09:00", "Standup"),
        ("2027-01-08", "09:00", "Standup"),
    ]
    # Each instance is its own commitment.
    cal.act(OWNER, items[0]["key"], "done", surface="os")
    statuses = [i["status"] for i in cal.occurrences(OWNER, date(2027, 1, 4), date(2027, 1, 10))]
    assert statuses == ["done", "planned", "planned", "planned"]


@pytest.mark.parametrize("moved_day", ["20270120", "20261220"])
def test_an_exception_moved_outside_its_original_window_shows_on_its_new_day_once(cal, moved_day):
    series = vevent(
        "s@x", "Standup", start="20270104T090000", end="20270104T091500", all_day=False, tzid="Europe/Paris",
        extra=("RRULE:FREQ=DAILY;COUNT=5",),
    )
    moved = vevent(
        "s@x", "Standup (moved)", start=f"{moved_day}T110000", end=f"{moved_day}T111500", all_day=False,
        tzid="Europe/Paris", extra=("RECURRENCE-ID;TZID=Europe/Paris:20270105T090000",),
    )
    import_bytes(cal, calendar_text("Work", [series, moved]), "w.ics")
    new_day = datetime.strptime(moved_day, "%Y%m%d").date()

    (item,) = cal.day(OWNER, new_day)
    assert item["title"] == "Standup (moved)" and item["key"].endswith("~20270105T090000")
    wide = cal.occurrences(OWNER, *YEAR)
    assert [i["key"] for i in wide].count(item["key"]) == 1 and len(wide) == 5
    assert cal.day(OWNER, date(2027, 1, 5)) == []


def test_a_patch_with_only_an_end_changes_the_end(cal):
    created = cal.create_event(OWNER, {"title": "Dentist", "start": "2027-01-06T10:30"})

    edited = cal.update_event(OWNER, created["key"], {"end": "2027-01-06T12:00"})

    assert (edited["start"], edited["end"]) == ("2027-01-06T10:30:00+01:00", "2027-01-06T12:00:00+01:00")
    with pytest.raises(cal.CalendarError, match="ends before it starts"):
        cal.update_event(OWNER, created["key"], {"end": "2027-01-06T09:00"})

    cal.set_prefs(OWNER, {"timezone": "UTC"})  # the stored start keeps its moment
    moved_zone = cal.update_event(OWNER, created["key"], {"end": "2027-01-06T12:00"})
    assert (moved_zone["start_utc"], moved_zone["end_utc"]) == ("2027-01-06T09:30:00Z", "2027-01-06T12:00:00Z")

    day = cal.create_event(OWNER, {"title": "Trip", "start": "2027-01-10", "all_day": True})
    assert cal.update_event(OWNER, day["key"], {"end": "2027-01-13"})["end_date"] == "2027-01-12"


# ── who may see what ─────────────────────────────────────────────────────────


def test_a_second_identity_sees_nothing_of_the_first(cal):
    import_bytes(cal, year_calendar("work"), "Work-2027.ics")
    key = cal.occurrences(OWNER, *YEAR)[0]["key"]

    assert cal.calendars("stranger") == []
    assert cal.occurrences("stranger", *YEAR) == []
    with pytest.raises(cal.NotFound):
        cal.occurrence("stranger", key)
    with pytest.raises(cal.NotFound):
        cal.act("stranger", key, "done", surface="os")
    with pytest.raises(cal.NotFound):
        cal.update_calendar("stranger", cal.calendars(OWNER)[0]["id"], {"name": "mine now"})
    assert cal.occurrence(OWNER, key, detail=False)["status"] == "planned"


def test_a_request_with_no_bound_identity_is_refused(cal):
    for bad in ("", None):
        with pytest.raises(cal.Forbidden):
            cal.occurrences(bad, *YEAR)
        with pytest.raises(cal.Forbidden):
            cal.preview_import(bad, year_calendar("work"), "w.ics")


def test_a_preview_made_by_one_identity_cannot_be_committed_by_another(cal):
    preview = cal.preview_import(OWNER, year_calendar("work"), "Work-2027.ics")

    with pytest.raises(cal.NotFound):
        cal.commit_import("stranger", preview["token"])
    assert cal.calendars("stranger") == [] and cal.calendars(OWNER) == []


def test_a_shared_space_never_reaches_a_private_calendar(cal):
    _, private = import_bytes(cal, calendar_text("Private", [_one("p@x", "Therapy")]), "p.ics", calendar_id="new")
    _, team = import_bytes(cal, calendar_text("Team", [_one("t@x", "Launch", klass="PUBLIC"), _one("s@x", "Salary talk", "20270105")]), "t.ics", calendar_id="new")
    cal.update_calendar(OWNER, team["calendar_id"], {"scope": "space:acme", "shared": True})

    shared = cal.occurrences(OWNER, *YEAR, view="space:acme")
    asked_by_id = cal.occurrences(OWNER, *YEAR, view="space:acme", calendar_ids=[private["calendar_id"]])

    assert sorted(i["title"] for i in shared) == ["Busy", "Launch"]  # a private entry is redacted
    assert all(i["description"] == "" for i in shared if i["title"] == "Busy")
    assert asked_by_id == []  # naming the private calendar's id changes nothing
    assert cal.occurrences(OWNER, *YEAR, view="space:other") == []
    # A space calendar that is not marked shared is not in the space view either.
    cal.update_calendar(OWNER, team["calendar_id"], {"shared": False})
    assert cal.occurrences(OWNER, *YEAR, view="space:acme") == []


def test_settings_are_validated_and_unknown_keys_are_refused(cal):
    with pytest.raises(cal.CalendarError):
        cal.set_prefs(OWNER, {"mode": "maximum"})
    with pytest.raises(cal.CalendarError):
        cal.set_prefs(OWNER, {"timezone": "Mars/Olympus"})
    with pytest.raises(cal.CalendarError):
        cal.set_prefs(OWNER, {"brieffing_time": "09:00"})  # a typo must not look saved
    saved = cal.set_prefs(OWNER, {"mode": "coach", "quiet_start": "22:00", "quiet_end": "8:00"})
    assert (saved["mode"], saved["quiet_end"]) == ("coach", "08:00")
    with pytest.raises(cal.Conflict):
        cal.set_prefs(OWNER, {"mode": "off"}, expected_revision=saved["revision"] - 1)


def test_a_new_profile_sends_nothing_until_the_user_opts_in(cal):
    fresh = cal.get_prefs("someone-new")

    assert fresh["mode"] == "off" and fresh["telegram"] is False and fresh["onboarded"] is False
    assert fresh["timezone"] == "" and fresh["timezone_effective"]


# ── remembering what helped ──────────────────────────────────────────────────


def test_finishing_after_asking_for_help_is_remembered_once_and_can_be_forgotten(cal, goal):
    from navig_calendar.store import get_store

    get_store().add_history(OWNER, goal["key"], "telegram", "help", {"kind": "step", "minutes": 5})
    cal.act(OWNER, goal["key"], "done", surface="os")
    cal.act(OWNER, goal["key"], "reopen", surface="os")
    cal.act(OWNER, goal["key"], "done", surface="os")

    notes = cal.notes(OWNER)
    assert [(n["kind"], n["text"]) for n in notes] == [("helped", "Finished after a short timed step: Ship the report")]
    assert cal.notes("stranger") == []  # another identity never sees it

    cal.forget_note(OWNER, notes[0]["id"])
    assert cal.notes(OWNER) == []


def test_finishing_without_help_records_nothing_about_the_user(cal, goal):
    cal.act(OWNER, goal["key"], "started", surface="os")
    cal.act(OWNER, goal["key"], "done", surface="os")

    assert cal.notes(OWNER) == []


def test_a_patch_without_an_end_keeps_the_entrys_length(cal):
    created = cal.create_event(OWNER, {"title": "Workshop", "start": "2027-01-04T09:00", "end": "2027-01-04T12:00"})
    same = cal.update_event(OWNER, created["key"], {"start": "2027-01-04T09:00:00"})
    assert same["end"][11:16] == "12:00"
    moved = cal.update_event(OWNER, created["key"], {"start": "2027-01-05T14:00"})
    assert (moved["start"][:16], moved["end"][:16]) == ("2027-01-05T14:00", "2027-01-05T17:00")

    trip = cal.create_event(OWNER, {"title": "Trip", "start": "2027-01-10", "end": "2027-01-13", "all_day": True})
    assert cal.update_event(OWNER, trip["key"], {"start": "2027-01-20"})["end_date"] == "2027-01-22"
    # A change of kind has no length to keep: a day entry given an hour lasts the default hour.
    timed = cal.update_event(OWNER, trip["key"], {"start": "2027-01-20T09:00", "all_day": False})
    assert timed["end"][:16] == "2027-01-20T10:00"


@pytest.mark.parametrize("exception_first", [False, True])
def test_an_exception_moved_to_another_zone_still_replaces_its_instance(cal, exception_first):
    series = vevent(
        "s@x", "Standup", start="20270104T090000", end="20270104T091500", all_day=False, tzid="Europe/Paris",
        extra=("RRULE:FREQ=DAILY;COUNT=3",),
    )
    moved = vevent(  # held from New York that day; the instance is still named on the series' clock
        "s@x", "Standup (NY)", start="20270105T100000", end="20270105T101500", all_day=False,
        tzid="America/New_York", extra=("RECURRENCE-ID;TZID=Europe/Paris:20270105T090000",),
    )
    entries = [moved, series] if exception_first else [series, moved]
    import_bytes(cal, calendar_text("Work", entries), "w.ics")

    items = cal.occurrences(OWNER, date(2027, 1, 4), date(2027, 1, 8))
    assert [(i["date"], i["start"][11:16], i["title"]) for i in items] == [
        ("2027-01-04", "09:00", "Standup"),
        ("2027-01-05", "16:00", "Standup (NY)"),
        ("2027-01-06", "09:00", "Standup"),
    ]
