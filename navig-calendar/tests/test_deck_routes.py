"""The deck routes NAVIG OS calls — the same service, behind an owner check."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import OWNER, calendar_text, vevent, year_calendar

from navig_calendar import deck_routes as routes

PARIS = ZoneInfo("Europe/Paris")


class Req(dict):
    """The slice of an aiohttp request the handlers read."""

    def __init__(self, body=None, *, query=None, match=None, local=True, user_id=None):
        super().__init__()
        if local:
            self["deck_auth_local"] = True
        if user_id is not None:
            self["deck_user_id"] = user_id
        self._body, self.query, self.match_info = body, query or {}, match or {}
        self.path = "/api/deck/calendar/test"
        self.content_length = len(json.dumps(body or {}))

    async def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


async def call(handler, *args, **kwargs):
    response = await handler(Req(*args, **kwargs))
    return response.status, json.loads(response.body)


def one_goal(day="20270104"):
    end = (datetime.strptime(day, "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d")
    return calendar_text("Work", [vevent("a@x", "Ship the report", start=day, end=end, description="Draft it. Send it.")])


@pytest.fixture
def os_app(cal, clock, monkeypatch):
    monkeypatch.setattr(routes, "_wake", lambda: None)
    clock.set(datetime(2027, 1, 4, 9, 0, tzinfo=PARIS))
    return cal


async def do_import(content: bytes, **commit):
    status, preview = await call(routes.import_preview, {"filename": "Work-2027.ics", "content": content.decode("utf-8")})
    assert status == 200, preview
    status, batch = await call(routes.import_commit, {"token": preview["data"]["token"], "actionable": True, **commit})
    assert status == 201, batch
    return preview["data"], batch["data"]


async def test_the_whole_slice_through_the_api_import_show_act(os_app):
    preview, batch = await do_import(one_goal())
    assert preview["counts"]["new"] == 1 and batch["counts"]["new"] == 1

    status, listing = await call(routes.occurrences_list, query={"from": "2027-01-04", "to": "2027-01-04"})
    (item,) = listing["data"]["items"]
    assert (status, item["all_day"], item["start"], item["status"]) == (200, True, None, "planned")

    status, acted = await call(routes.occurrence_act, {"action": "done", "revision": item["revision"]}, match={"key": item["key"]})
    assert status == 200 and acted["data"]["status"] == "done"

    status, detail = await call(routes.occurrence_get, match={"key": item["key"]})
    assert [h["action"] for h in detail["data"]["history"]] == ["done"]


async def test_a_file_travels_as_json_text_so_a_linked_brain_works_too(os_app):
    content = year_calendar("life").decode("utf-8")

    status, preview = await call(routes.import_preview, {"filename": "Life-2027.ics", "content": content})

    assert status == 200 and preview["data"]["counts"]["total"] == 119
    assert "Жизнь 2027" in preview["data"]["name"]  # UTF-8 survived the round trip


async def test_a_stale_revision_is_a_409_with_the_current_state(os_app):
    await do_import(one_goal())
    _, listing = await call(routes.occurrences_list, query={"from": "2027-01-04"})
    item = listing["data"]["items"][0]
    await call(routes.occurrence_act, {"action": "started", "revision": item["revision"]}, match={"key": item["key"]})

    status, body = await call(routes.occurrence_act, {"action": "skip", "revision": item["revision"]}, match={"key": item["key"]})

    assert status == 409 and body["code"] == "conflict"
    assert body["current"]["status"] == "started"  # the client can show what actually happened


async def test_errors_map_to_honest_statuses(os_app):
    assert (await call(routes.occurrence_get, match={"key": "ev_nope"}))[0] == 404
    assert (await call(routes.occurrence_act, {"action": "explode"}, match={"key": "ev_nope"}))[0] == 400
    assert (await call(routes.import_preview, {"filename": "x.ics", "content": "not a calendar"}))[0] == 400
    assert (await call(routes.import_commit, {"token": "pv_expired"}))[0] == 404
    assert (await call(routes.prefs_patch, {"mode": "maximum"}))[0] == 400
    assert (await call(routes.import_preview, {"filename": "x.ics"}))[0] == 400
    status, body = await call(routes.import_preview, {"filename": "big.ics", "content": "x" * (routes.MAX_IMPORT_BYTES + 1)})
    assert status == 413 and body["code"] == "too_large"


async def test_only_the_owner_gets_in_and_the_principal_is_never_taken_from_the_body(os_app, monkeypatch):
    await do_import(one_goal())
    from navig_calendar import identity

    with monkeypatch.context() as scoped:
        scoped.setattr(identity, "principal_for_deck", lambda request: None)  # not the operator
        for handler, kwargs in (
            (routes.state, {}),
            (routes.occurrences_list, {"query": {"from": "2027-01-04"}}),
            (routes.prefs_get, {}),
            (routes.import_preview, {"body": {"filename": "x.ics", "content": one_goal().decode()}}),
            (routes.activity, {}),
        ):
            status, body = await call(handler, kwargs.get("body"), query=kwargs.get("query"), local=False, user_id=777)
            assert status == 403 and "Ship the report" not in json.dumps(body)

    # A body that names another principal is ignored: the request still acts for its own.
    status, listing = await call(routes.occurrences_list, {"principal": "stranger"}, query={"from": "2027-01-04", "principal": "stranger"})
    assert status == 200 and len(listing["data"]["items"]) == 1
    assert os_app.calendars("stranger") == []


async def test_a_switched_off_module_serves_nothing(os_app, monkeypatch):
    await do_import(one_goal())
    monkeypatch.setattr(routes, "_module_on", lambda: False)

    status, body = await call(routes.occurrences_list, query={"from": "2027-01-04"})

    assert status == 404 and body["code"] == "module_off"


async def test_settings_round_trip_with_a_revision(os_app):
    _, current = await call(routes.prefs_get)
    status, saved = await call(routes.prefs_patch, {"mode": "coach", "telegram": True, "revision": current["data"]["revision"]})
    assert status == 200 and saved["data"]["mode"] == "coach"

    status, _ = await call(routes.prefs_patch, {"mode": "off", "revision": current["data"]["revision"]})
    assert status == 409  # somebody saved in between — reload, do not overwrite


async def test_state_reports_health_without_pretending(os_app):
    await do_import(one_goal())
    await call(routes.prefs_patch, {"mode": "coach"})

    status, body = await call(routes.state)

    health = body["data"]["health"]
    assert status == 200
    assert health["plan"] == {"first": "2027-01-04", "last": "2027-01-04", "open_ended": False}
    assert health["delivery"]["brain_running"] is False  # no gateway is bound in a test
    assert health["delivery"]["telegram_running"] is False
    assert health["next"] is None or health["next"]["kind"] in ("briefing", "checkin", "review")
    assert health["ai"] is False  # coach mode, and no provider: said plainly


async def test_dry_run_shows_what_would_be_sent_and_sends_nothing(os_app, delivery):
    await do_import(one_goal())
    await call(routes.prefs_patch, {"mode": "coach", "telegram": True})

    status, body = await call(routes.dry_run, {"at": "2027-01-04T09:00"})

    (would,) = body["data"]["would_send"]
    assert (status, would["kind"], would["at_local"]) == (200, "briefing", "2027-01-04T09:00:00+01:00")
    assert "Ship the report" in would["body"]
    assert delivery.feed_rows == {} and delivery.telegram_sent == []


async def test_the_test_message_is_labelled_and_reports_each_channel(os_app, delivery):
    await call(routes.prefs_patch, {"mode": "reminders", "telegram": True})

    status, body = await call(routes.send_test)

    assert status == 200 and body["data"]["state"] == "accepted"
    assert body["data"]["outcomes"] == {"feed": {"state": "recorded"}, "telegram": {"state": "accepted"}}
    assert delivery.telegram_sent[0]["title"] == "Test message from NAVIG Calendar"


async def test_help_returns_a_checklist_or_one_step_that_fits(os_app):
    await do_import(one_goal())
    _, listing = await call(routes.occurrences_list, query={"from": "2027-01-04"})
    key = listing["data"]["items"][0]["key"]

    _, full = await call(routes.occurrence_help, {}, match={"key": key})
    _, short = await call(routes.occurrence_help, {"minutes": 5}, match={"key": key})

    assert full["data"]["kind"] == "checklist"
    assert full["data"]["prepared"][0]["content"] == "- [ ] Draft it.\n- [ ] Send it."
    assert (short["data"]["step"], short["data"]["rest"]) == ("Draft it.", ["Send it."])


async def test_undo_and_local_entries_through_the_api(os_app):
    _, batch = await do_import(one_goal())
    status, created = await call(routes.event_create, {"title": "Dentist", "start": "2027-01-06T10:30", "idempotency_key": "k"})
    assert status == 201 and created["data"]["read_only"] is False

    status, _ = await call(routes.import_rollback, match={"batch": batch["batch_id"]})
    _, listing = await call(routes.occurrences_list, query={"from": "2027-01-01", "to": "2027-01-31"})

    assert status == 200 and [i["title"] for i in listing["data"]["items"]] == ["Dentist"]
    assert (await call(routes.event_delete, match={"id": created["data"]["key"]}))[0] == 200


async def test_what_the_coach_remembers_can_be_read_and_forgotten(os_app):
    _, note = await call(routes.notes_add, {"kind": "helped", "text": "short steps before lunch work best"})
    _, listed = await call(routes.notes_list)
    assert [n["text"] for n in listed["data"]] == ["short steps before lunch work best"]

    assert (await call(routes.notes_delete, match={"id": note["data"]["id"]}))[0] == 200
    await call(routes.notes_add, {"text": "a"})
    _, cleared = await call(routes.notes_clear)
    assert cleared["data"] == {"removed": 1} and (await call(routes.notes_list))[1]["data"] == []


def test_every_route_is_registered_with_literals_before_placeholders():
    class Router:
        def __init__(self):
            self.paths = []

        def _add(self, path, handler):
            self.paths.append(path)

        add_get = add_post = add_patch = add_delete = _add

    class App:
        router = Router()

    routes.register(App())
    paths = App.router.paths

    assert all(p.startswith("/api/deck/calendar/") for p in paths)
    assert paths.index("/api/deck/calendar/occurrences/{key}/act") < paths.index("/api/deck/calendar/occurrences/{key}")
    assert len(paths) == 24


def test_the_owner_day_is_computed_on_the_brain_not_the_client(os_app):
    assert routes._day(None, date(2027, 1, 4)) == date(2027, 1, 4)
    with pytest.raises(os_app.CalendarError):
        routes._day("yesterday", date(2027, 1, 4))
    assert OWNER == "owner"


def test_a_mini_app_user_must_be_the_operator_not_merely_allowed(cal):
    from conftest import OPERATOR_ID

    from navig_calendar import identity

    assert identity.principal_for_deck(Req(local=True)) == OWNER
    assert identity.principal_for_deck(Req(local=False, user_id=OPERATOR_ID)) == OWNER
    assert identity.principal_for_deck(Req(local=False, user_id=str(OPERATOR_ID))) == OWNER
    assert identity.principal_for_deck(Req(local=False, user_id=777)) is None  # on the allowlist, not the owner
    assert identity.principal_for_deck(Req(local=False)) is None  # no identity at all
    assert identity.principal_for_deck(Req(local=False, user_id="not-a-number")) is None  # unreadable fails closed
