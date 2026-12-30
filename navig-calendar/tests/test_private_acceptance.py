"""Acceptance against a user's OWN calendars — files that are never in this repository.

Point ``NAVIG_CALENDAR_ACCEPTANCE_DIR`` at a folder holding ``Work-2027.ics`` and
``Life-2027.ics`` and this module imports them into an isolated temporary profile, checks
every entry against an independent reading of the file, and lives through the whole year
under a controlled clock. Without the variable the module is skipped: the synthetic year in
``test_year_simulation.py`` covers the same behaviour on generated data, and the real-file
run simply has not been done.

Nothing from the files is written to the repository, printed, or put in an assertion
message: every comparison is on digests and counts.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import pytest
import yearsim
from conftest import OWNER, import_bytes

from navig_calendar import timecalc, watcher

_DIR = os.environ.get("NAVIG_CALENDAR_ACCEPTANCE_DIR", "")
pytestmark = pytest.mark.skipif(
    not _DIR, reason="set NAVIG_CALENDAR_ACCEPTANCE_DIR to a folder with Work-2027.ics and Life-2027.ics"
)

EXPECTED = {
    "Work-2027.ics": {"count": 121, "first": "2026-12-19", "last": "2027-12-28"},
    "Life-2027.ics": {"count": 119, "first": "2026-12-19", "last": "2027-12-31"},
}
FIRST, LAST = date(2026, 12, 19), date(2027, 12, 31)


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


def _unescape(value: str) -> str:
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def _independent_reading(data: bytes) -> dict[str, tuple[str, str, str]]:
    """``uid → (start day, exclusive end day, digest of title + description)``, read with a
    dozen lines of RFC 5545 unfolding that share nothing with the code under test."""
    text = data.decode("utf-8").replace("\r\n", "\n")
    lines = re.sub(r"\n[ \t]", "", text).split("\n")
    out: dict[str, tuple[str, str, str]] = {}
    current: dict[str, str] = {}
    for line in lines:
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT":
            out[current["UID"]] = (
                current["DTSTART"], current["DTEND"],
                _digest(_unescape(current.get("SUMMARY", "")).strip(), _unescape(current.get("DESCRIPTION", "")).strip()),
            )
        elif ":" in line:
            head, value = line.split(":", 1)
            current[head.split(";", 1)[0]] = value
    return out


def _iso(compact: str) -> str:
    return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"


@pytest.fixture
def files() -> dict[str, bytes]:
    folder = Path(_DIR)
    missing = [name for name in EXPECTED if not (folder / name).is_file()]
    assert not missing, f"missing in NAVIG_CALENDAR_ACCEPTANCE_DIR: {missing}"
    return {name: (folder / name).read_bytes() for name in EXPECTED}


def test_the_files_are_the_shape_that_was_verified_outside_the_application(files):
    for name, expected in EXPECTED.items():
        reading = _independent_reading(files[name])
        days = sorted(_iso(start) for start, _end, _ in reading.values())

        assert len(reading) == expected["count"], name
        assert (days[0], days[-1]) == (expected["first"], expected["last"]), name
        assert b"RRULE" not in files[name], name
        assert sum(1 for line in files[name].split(b"\r\n") if line[:1] in (b" ", b"\t")) > 100, name  # folded lines


def test_every_entry_arrives_with_its_uid_date_title_description_and_exclusive_end(cal, files):
    from navig_calendar.snapshot import parse_ics

    total = 0
    for name, data in files.items():
        reading = _independent_reading(data)
        parsed = parse_ics(data)
        assert parsed.issues == [], name
        assert {e.uid for e in parsed.events} == set(reading), name
        for event in parsed.events:
            start, end, digest = reading[event.uid]
            assert event.all_day is True
            assert (event.start, event.end) == (_iso(start), _iso(end)), "a date or its exclusive end differs"
            assert _digest(event.title, event.description) == digest, "a title or an unfolded description differs"
            assert event.klass == "PRIVATE" and event.transparent is True
        _, batch = import_bytes(cal, data, name, calendar_id="new")
        assert batch["counts"]["new"] == EXPECTED[name]["count"]
        total += len(parsed.events)

    items = cal.occurrences(OWNER, FIRST, LAST)
    assert total == 240 and len(items) == 240 and len({i["key"] for i in items}) == 240
    assert len(cal.calendars(OWNER)) == 2
    assert all(i["all_day"] and i["start"] is None and i["date"] == i["end_date"] for i in items)
    # What the service serves is what the file said, entry for entry.
    served = Counter((i["date"], _digest(i["title"], i["description"])) for i in items)
    wanted = Counter(
        (_iso(start), digest) for data in files.values() for start, _end, digest in _independent_reading(data).values()
    )
    assert served == wanted


def test_importing_twice_and_restarting_still_yields_exactly_240_in_two_calendars(cal, files):
    from navig_calendar import store

    for name, data in files.items():
        import_bytes(cal, data, name, calendar_id="new")
    keys = {i["key"] for i in cal.occurrences(OWNER, FIRST, LAST)}

    for name, data in files.items():  # again
        preview, batch = import_bytes(cal, data, name)
        assert preview["identical"] is True and batch["counts"]["new"] == 0
    store.reset_store()  # the brain restarted
    for name, data in files.items():  # and again, under another filename
        preview, _ = import_bytes(cal, data, "renamed-" + name)
        assert preview["target"]["reason"] == "identical_file"

    items = cal.occurrences(OWNER, FIRST, LAST)
    assert len(items) == 240 and {i["key"] for i in items} == keys
    assert sorted(c["events"] for c in cal.calendars(OWNER)) == [119, 121]


async def test_the_whole_real_year_is_lived_through_without_duplicates_or_lost_progress(cal, clock, files, monkeypatch):
    from navig_calendar import store as store_mod

    store_mod.reset_store()
    monkeypatch.setattr(store_mod, "default_db_path", lambda: Path(":memory:"))
    monkeypatch.setattr(timecalc, "system_zone_name", lambda: "UTC")  # a brain on a UTC host
    delivery = yearsim.TimedDelivery(clock)
    watcher.set_delivery(delivery)
    _, work = import_bytes(cal, files["Work-2027.ics"], "Work-2027.ics", calendar_id="new")
    import_bytes(cal, files["Life-2027.ics"], "Life-2027.ics", calendar_id="new")
    cal.set_prefs(OWNER, {**yearsim.PROFILE, "pauses": [yearsim.holiday_pause(work["calendar_id"])]})
    window = cal.occurrences(OWNER, FIRST, LAST)
    assert len(window) == 240

    expected = await yearsim.live(cal, clock, FIRST, LAST, FIRST)
    result = yearsim.check(
        cal, delivery, FIRST, LAST, window=window, work_calendar_id=work["calendar_id"], expected=expected, total=240
    )

    assert result["announced"] + result["paused"] == 240
    assert result["max_per_day"] <= 3
    for name, data in files.items():
        preview, _ = import_bytes(cal, data, name)
        assert preview["identical"] is True
    final = cal.occurrences(OWNER, FIRST, LAST)
    assert len(final) == 240 and {i["key"]: i["status"] for i in final} == result["statuses"]
    assert FIRST + timedelta(days=377) == LAST
