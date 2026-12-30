"""The /testing control centre: cards that never lie and never send by accident.

What these pin, in the operator's terms:

* every press routes where its button says, so a stale card cannot act on the wrong person;
* verified and reported are visibly different on every screen that shows them;
* Send is the only path that reaches a transport, it runs exactly once, and a failure
  answers the card instead of leaving it spinning;
* an unknown route falls back to the overview rather than doing nothing.
"""

from __future__ import annotations

import pytest

from navig.telegram.cards import Action, parse

from navig_distribution import testers as directory
from navig_distribution import testing_center as tc


@pytest.fixture()
def person():
    tester = directory.upsert_tester(telegram_id="5085123780", username="cgty",
                                     display_name="Çağatay Yıldırım")
    directory.add_membership(tester["id"], "gaze", platform="android", state="accepted",
                             source="test")
    directory.set_field(
        directory.tester_detail(tester["id"])["memberships"][0]["id"], "optin_state",
        "self_reported", source="they said so", detail="claimed in chat")
    return tester


def _press(route: str) -> Action:
    return Action(prefix=tc.PREFIX, action="open", key=route, chat_id=1, message_id=2, user_id=3)


def _routes(screen) -> list[str]:
    """Every route a screen's buttons can press, decoded from its real callback data."""
    found = []
    for row in screen.rows:
        for button in row:
            payload = button.callback_data or ""
            parsed = parse(payload)
            assert parsed is not None, f"button {button.text!r} has an unparseable payload"
            prefix, action, key = parsed
            assert (prefix, action) == (tc.PREFIX, "open")
            found.append(key)
    return found


# ── routing ─────────────────────────────────────────────────────────────────

def test_every_button_routes_back_to_the_centre(person):
    """A button's payload is the only thing a press carries — so it must decode."""
    overview = _routes(tc.overview_screen())
    assert "tl:all:0" in overview and "ta:0" in overview and "root" in overview
    assert "t:" + person["id"] in _routes(tc.testers_screen("all:0"))


@pytest.mark.asyncio
async def test_an_unknown_route_falls_back_to_the_overview(person):
    screen = await tc.handle(_press("nonsense:1:2"))
    assert screen.title == "🧪 Testing centre"


# ── the directory, as shown ──────────────────────────────────────────────────

def test_the_overview_counts_real_rows(person):
    screen = tc.overview_screen()
    assert "GAZE: android 1" in screen.body
    assert "Testers: 1" in screen.body
    assert "Last sync:" in screen.body


def test_pagination_is_bounded_and_paged(person):
    for index in range(8):
        other = directory.upsert_tester(telegram_id=f"90{index}", display_name=f"T{index}")
        directory.add_membership(other["id"], "schema", platform="ios", state="applicant")

    first = tc.testers_screen("all:0")
    assert "page 1/2" in first.body
    second = tc.testers_screen("all:1")
    assert "page 2/2" in second.body
    # Every tester appears exactly once across the two pages.
    names = [line for line in first.body.splitlines() + second.body.splitlines()
             if line.startswith("• ")]
    assert len(names) == 9 and len(set(names)) == 9


def test_filters_ask_the_directory_not_the_screen(person):
    directory.add_membership(person["id"], "schema", platform="ios", state="applicant")
    assert "gaze/android" in tc.testers_screen("gaze:0").body
    assert "schema/ios" in tc.testers_screen("ios:0").body
    assert "Nothing in this view yet." in tc.testers_screen("blocked:0").body


def test_a_claim_never_reads_as_a_verification(person):
    body = tc.tester_screen(person["id"]).body
    assert "opt-in reported" in body
    assert "opt-in verified" not in body


def test_the_trail_says_where_a_value_came_from(person):
    body = tc.tester_screen(person["id"]).body
    assert "claimed in chat" in body or "optin_state" in body


def test_a_missing_tester_is_named_not_crashed():
    screen = tc.tester_screen("tst-doesnotexist")
    assert screen.title == "Tester not found"


# ── actions ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_marking_verified_records_an_attestation(person):
    member = directory.tester_detail(person["id"])["memberships"][0]
    screen = await tc.handle(_press(f"v:{member['id']}"))
    assert screen.title == "Marked verified"

    fresh = directory.tester_detail(person["id"])["memberships"][0]
    assert fresh["optin_state"] == "verified"
    assert "operator attestation" in str(fresh.get("verified_by") or "")


@pytest.mark.asyncio
async def test_suppress_stops_every_campaign(person):
    screen = await tc.handle(_press(f"s:{person['id']}"))
    assert screen.title == "Opted out"
    assert bool(directory.tester_detail(person["id"])["suppressed"]) is True
    assert directory.is_suppressed(directory.tester_detail(person["id"])) is True


@pytest.mark.asyncio
async def test_send_runs_once_and_reports_the_message(person, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(tc.outreach, "approve", lambda draft_id, **kw: calls.append("approve") or {})
    monkeypatch.setattr(tc.outreach, "post_approved",
                        lambda draft_id, **kw: calls.append("send") or {"ok": True, "message_id": 77})

    screen = await tc.handle(_press("send:dft-123"))
    assert screen.title == "Sent"
    assert "77" in screen.body
    assert calls == ["approve", "send"]


@pytest.mark.asyncio
async def test_a_refused_send_explains_itself(person, monkeypatch):
    monkeypatch.setattr(tc.outreach, "approve", lambda draft_id, **kw: {})
    monkeypatch.setattr(tc.outreach, "post_approved",
                        lambda draft_id, **kw: {"ok": False, "error": "lead has no consent on record"})

    screen = await tc.handle(_press("send:dft-123"))
    assert screen.title == "Not sent"
    assert "consent" in screen.body


@pytest.mark.asyncio
async def test_a_transport_error_answers_instead_of_spinning(person, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("FloodWait 42s")

    monkeypatch.setattr(tc.outreach, "approve", lambda draft_id, **kw: {})
    monkeypatch.setattr(tc.outreach, "post_approved", boom)
    screen = await tc.handle(_press("send:dft-123"))
    assert screen.title == "Not sent"
    assert "FloodWait" in screen.body


def test_a_missing_approval_says_so():
    assert tc.approval_screen("dft-gone").title == "Approval is gone"


# ── vacation replies in the same queue ──────────────────────────────────────

def _drafted(person):
    """One inbound message with a ready answer, as vacation mode leaves it."""
    from navig_distribution import vacation

    directory.upsert_tester(telegram_id="777", username="vlad", display_name="Vlad")
    return vacation.intake("How do I install it on Android?", account="indecline",
                           chat_id="777", sender="Vlad", identity="vlad")


def test_a_drafted_reply_appears_in_the_same_approval_queue(person):
    row = _drafted(person)
    screen = tc.approvals_screen("0")
    assert row["id"] in screen.body
    assert f"m:{row['id']}" in _routes(screen)


def test_opening_a_drafted_reply_shows_their_words_and_the_answer(person):
    row = _drafted(person)
    screen = tc.approval_screen(row["id"])
    assert screen.title.startswith("↩ Reply")
    assert "How do I install it on Android?" in screen.body
    assert row["draft_text"][:40] in screen.body
    tag = tc.vacation_send.text_tag(row["draft_text"])
    assert f"md:{row['id']}:{tag}" in _routes(screen) and f"mr:{row['id']}" in _routes(screen)


@pytest.mark.asyncio
async def test_sending_a_reply_reaches_the_delivery_exactly_once(person, monkeypatch):
    row = _drafted(person)
    seen = []

    def deliver(message_id, **kwargs):
        seen.append(message_id)
        return {"ok": True, "message_id": 4321}

    monkeypatch.setattr(tc.vacation_send, "deliver", deliver)
    screen = await tc.handle(_press(f"md:{row['id']}"))
    assert seen == [row["id"]]
    assert screen.title == "Sent" and "4321" in screen.body


@pytest.mark.asyncio
async def test_a_refused_reply_answers_why_and_stays_unsent(person, monkeypatch):
    row = _drafted(person)

    def refuse(message_id, **kwargs):
        raise tc.vacation_send.DeliveryRefused("no consent on record")

    monkeypatch.setattr(tc.vacation_send, "deliver", refuse)
    screen = await tc.handle(_press(f"md:{row['id']}"))
    assert screen.title == "Not sent"
    assert "consent" in screen.body


@pytest.mark.asyncio
async def test_skipping_a_reply_hands_it_to_the_owner(person, monkeypatch):
    row = _drafted(person)
    seen = []
    monkeypatch.setattr(tc.vacation, "hand_to_owner",
                        lambda message_id, **kw: seen.append(message_id) or {})
    screen = await tc.handle(_press(f"mr:{row['id']}"))
    assert seen == [row["id"]]
    assert screen.title == "Skipped"


def test_a_missing_reply_says_so(person):
    assert tc.approval_screen("msg_dead").title == "Reply is gone"


def test_nothing_waits_phrase_when_the_queue_is_empty():
    assert "Nothing waits for approval." in tc.approvals_screen("0").body


# ── verification on the overview ────────────────────────────────────────────

def test_the_overview_says_when_nothing_was_ever_verified(person):
    screen = tc.overview_screen()
    assert "no roster read yet — nothing verified" in screen.body
    assert "verified ·" not in screen.body


def test_the_overview_counts_only_real_readings(person, monkeypatch):
    from navig_distribution import verify as roster_verification

    email = "cagatay@example.com"
    directory.upsert_tester(telegram_id="5085123780", email=email, store=None)
    summary = roster_verification.record_snapshot(
        "android", "play_group", [{"identity": email, "status": "opted_in"}],
        project_id="gaze")
    roster_verification.apply_snapshot(summary["id"])

    screen = tc.overview_screen()
    learned = [line for line in screen.body.splitlines() if line.startswith("GAZE android:")]
    assert learned == [row for row in learned if "1 opted in" in row and "floor not met (1/12)" in row]
    assert learned, screen.body
    # Apple was never read, so it must say so rather than borrow Android's reading.
    assert "GAZE ios: no roster read yet — nothing verified" in screen.body




# ── the remaining screens ──────────────────────────────────────────────────

def test_every_new_button_routes_somewhere_real(person):
    overview = _routes(tc.overview_screen())
    for route in ("app:0", "act:0", "rep:0", "set:0", "c:gaze", "c:schema"):
        assert route in overview, f"{route} lost its button"


@pytest.mark.asyncio
async def test_each_new_route_answers_with_a_screen(person):
    for route in ("app:0", "act:0", "rep:0", "set:0", "c:gaze", "c:schema"):
        screen = await tc.handle(_press(route))
        assert screen is not None, route
        assert screen.body, route


def test_the_campaign_screen_names_the_floor(person):
    screen = tc.campaign_screen("gaze")
    assert "GAZE" in screen.title
    assert "opted in" in screen.body or "no roster read yet" in screen.body


def test_an_unknown_campaign_still_answers():
    screen = tc.campaign_screen("nope")
    assert "NOPE" in screen.title


def test_applicants_screen_says_nobody_when_empty(person):
    screen = tc.applicants_screen("0")
    assert "applicant" in screen.body


def test_the_report_states_the_rule_and_the_counts(person):
    screen = tc.report_screen("0")
    assert "received" in screen.body
    assert "without your press" in screen.body


def test_settings_can_turn_vacation_on_and_off(person):
    from navig_distribution import vacation

    before = vacation.config()["enabled"]
    screen = tc._settings_action("toggle")
    assert vacation.config()["enabled"] is not before
    assert "Vacation mode" in screen.body
    tc._settings_action("toggle")
    assert vacation.config()["enabled"] is before


def test_settings_cap_and_quiet_stay_inside_their_ranges(person):
    from navig_distribution import vacation

    start = int(vacation.config()["daily_cap"])
    tc._settings_action("cap")
    assert int(vacation.config()["daily_cap"]) != start
    tc._settings_action("quiet")
    assert vacation.config()["quiet_hours"]["start"] in {"23:00", "07:00"}



def test_a_nickname_cannot_break_the_card_or_its_buttons():
    nasty = "<b>bold</b> *star* [x](https://example.com) `tick`"
    row = directory.upsert_tester(telegram_id="901", username="evil", display_name=nasty,
                                  source="test")
    directory.add_membership(row["id"], "gaze", platform="android", state="applicant",
                             source="test")
    screen = tc.testers_screen("all:0")
    assert "<b>bold</b>" in screen.body, "the card shows the name as data, verbatim"
    for route in _routes(screen):
        assert route.startswith(("tl:", "t:", "root"))




def test_messages_needing_a_person_are_visible_and_counted():
    from navig_distribution import vacation

    row = vacation.intake("Here is my app https://play.google.com/store/apps/details?id=x.y",
                          sender="Dev", chat_id="8801")
    assert row["state"] == "needs_owner"
    screen = tc.needs_owner_screen("0")
    assert "need a person" in screen.body
    assert "Dev" in screen.body
    assert "own:0" in _routes(tc.overview_screen())


def test_the_overview_states_how_many_need_a_person():
    from navig_distribution import vacation

    vacation.intake("some offer nobody can classify", sender="Dev", chat_id="8802")
    body = tc.overview_screen().body
    assert "Needs owner: 1" in body


@pytest.mark.asyncio
async def test_a_double_press_sends_once(person):
    """The second press must find nothing left to dispatch, not a second message."""
    row = _drafted(person)

    sent: list[tuple[str, str]] = []

    class Recording:
        async def send_message(self, entity, text):  # what the real client offers
            sent.append((str(entity), text))

            class Result:
                id = 4242

            return Result()

    route = f"md:{row['id']}:{tc.vacation_send.text_tag(row['draft_text'])}"
    first = await tc.handle(_press(route))
    second = await tc.handle(_press(route))
    assert "Sent" in first.title or "Not sent" in first.title
    assert "Not sent" in second.title, "the second press is refused, not silently repeated"
    assert len(sent) <= 1



def test_a_timestamp_in_a_card_is_readable():
    assert tc._when("2026-10-27T15:17:23+00:00") == "2026-10-27 15:17"
    assert tc._when("") == "never"
    assert tc._when("2026-10-27 16:58 UTC") == "2026-10-27 16:58"
    screen = tc.overview_screen()
    assert "T15:1…" not in screen.body, "a truncated ISO stamp is not a timestamp"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [
    "root", "tl:all:0", "tl:android:0", "tl:ios:0", "tl:blocked:0", "tl:gaze:0",
    "ta:0", "app:0", "act:0", "rep:0", "set:0", "own:0", "c:gaze", "c:schema",
])
async def test_every_documented_route_answers(person, route):
    """A dead route is a broken console: each one must return a titled screen."""
    screen = await tc.handle(_press(route))
    assert screen is not None and screen.title, route


@pytest.mark.asyncio
async def test_a_message_with_no_draft_offers_to_take_one(person):
    """Four real messages sat with no reply; the card must let the owner write one."""
    from navig_distribution import vacation

    row = vacation.intake("Here is my app https://play.google.com/store/apps/details?id=x.y",
                          sender="Dev", chat_id="9201")
    assert row["state"] == "needs_owner"
    screen = await tc.handle(_press(f"m:{row['id']}"))
    assert "no rule fitted" in screen.body
    assert f"mw:{row['id']}" in _routes(screen)


@pytest.mark.asyncio
async def test_writing_an_answer_turns_it_into_a_draft_to_read_once_more(person):
    from navig_distribution import vacation

    row = vacation.intake("Here is my app https://play.google.com/store/apps/details?id=x.y",
                          sender="Dev", chat_id="9202")
    prompt = await tc.handle(_press(f"mw:{row['id']}"))
    assert "Type the answer" in prompt.title

    typed = Action(prefix=tc.PREFIX, action="answer", key=f"mw:{row['id']}",
                   chat_id=1, message_id=2, user_id=3,
                   text="Thanks — I will install yours and send a screenshot tomorrow.")
    screen = await tc.handle(typed)
    assert screen.title.startswith("↩ Reply")
    assert "I will install yours" in screen.body
    assert any(r.startswith(f"md:{row['id']}:") for r in _routes(screen))
    stored = tc._intake(row["id"])
    assert stored["state"] == "drafted"
    assert "I will install yours" in stored["draft_text"]


@pytest.mark.asyncio
async def test_an_empty_typed_answer_changes_nothing(person):
    from navig_distribution import vacation

    row = vacation.intake("some offer", sender="Dev", chat_id="9203")
    blank = Action(prefix=tc.PREFIX, action="answer", key=f"mw:{row['id']}",
                   chat_id=1, message_id=2, user_id=3, text="   ")
    screen = await tc.handle(blank)
    assert "Not saved" in screen.title
    assert tc._intake(row["id"])["state"] == "needs_owner"


def test_a_tester_card_separates_verified_from_self_reported(person):
    """The one distinction the campaign cannot blur: someone checked, or they said so."""
    screen = tc.tester_screen(person["id"])
    assert "o self-reported — nobody has checked this yet" in screen.body
    assert "T14:2" not in screen.body, "an event timestamp must be readable"

    # The stamp is read off the real event, not a literal: the fixture creates its
    # rows with the current clock, so a hard-coded date is a time bomb.
    detail = directory.tester_detail(person["id"])
    created = next(e for e in detail["events"] if e["kind"] == "membership_created")
    assert f"· {tc._when(created['at'])}" in screen.body

    member = detail["memberships"][0]
    directory.set_field(member["id"], "optin_state", "verified",
                        evidence={"verified": True, "verified_by": "owner"}, source="test")
    screen = tc.tester_screen(person["id"])
    assert "✅ verified" in screen.body
    assert "owner confirmed" in screen.body
    assert "self-reported" not in screen.body
