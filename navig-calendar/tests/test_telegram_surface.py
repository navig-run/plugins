"""The calendar in Telegram: commands, buttons that cannot be forged or replayed, replies.

The channel is a fake that records Bot API calls. Nothing here reaches Telegram.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from conftest import OPERATOR_ID, OWNER, calendar_text, callback, import_bytes, vevent

from navig_calendar import compose, tg, watcher
from navig_calendar.outbound import BrainDelivery, bind_gateway
from navig_calendar.store import get_store

PARIS = ZoneInfo("Europe/Paris")
DAY = date(2027, 1, 4)
STRANGER = 9999
TITLE = "Проверка входа в тестовое приложение"
DESCRIPTION = "Открой чистый профиль. Затем повтори вход с тестовым ключом. Запиши результат."


def goal(uid, title, day=DAY, description=DESCRIPTION):
    return vevent(uid, title, start=day.strftime("%Y%m%d"), end=(day + timedelta(days=1)).strftime("%Y%m%d"), description=description)


@pytest.fixture
def one(cal, clock):
    clock.set(datetime(2027, 1, 4, 9, 0, tzinfo=PARIS))
    cal.set_prefs(OWNER, {"mode": "coach", "telegram": True, "language": "ru"})
    import_bytes(cal, calendar_text("Работа", [goal("a@x", TITLE)]), "w.ics")
    return cal


def texts(channel, method="sendMessage"):
    return [p["text"] for m, p in channel.calls if m == method]


def toast(channel):
    return channel.last("answerCallbackQuery")


# ── commands ─────────────────────────────────────────────────────────────────


async def test_today_shows_the_agenda_with_a_button_per_entry(one, channel):
    await tg.cmd_today(channel, OPERATOR_ID, user_id=OPERATOR_ID)

    text = texts(channel)[-1]
    assert "<b>Сегодня, пн, 4 янв</b>" in text
    assert f"1. {TITLE}" in text
    assert [b["text"] for b in channel.buttons()] == [f"1 · {tg._short(TITLE)}"]
    assert len(tg._short(TITLE)) == 28 and tg._short(TITLE).endswith("…")
    assert all(len(b["callback_data"].encode()) <= 64 for b in channel.buttons())


async def test_a_long_range_is_paginated_never_dumped(cal, clock, channel):
    clock.set(datetime(2027, 1, 1, 9, 0, tzinfo=PARIS))
    days = [date(2027, 1, 1) + timedelta(days=n) for n in range(25)]
    import_bytes(cal, calendar_text("Work", [goal(f"g{n}@x", f"Goal {n:02d}", d) for n, d in enumerate(days)]), "w.ics")

    await tg.cmd_month(channel, OPERATOR_ID, user_id=OPERATOR_ID)

    page = texts(channel)[-1]
    assert page.count("Goal ") == tg.PAGE and "Page 1 of 4" in page
    await tg.handle(channel, callback(channel.press("Next")), channel.press("Next"))
    assert "Page 2 of 4" in texts(channel, "editMessageText")[-1]
    assert "Goal 08" in texts(channel, "editMessageText")[-1]


@pytest.mark.parametrize("command", [tg.cmd_today, tg.cmd_tomorrow, tg.cmd_week, tg.cmd_month, tg.cmd_next])
async def test_every_view_command_answers(one, channel, command):
    await command(channel, OPERATOR_ID, user_id=OPERATOR_ID)

    assert len(texts(channel)) == 1 and "<b>" in texts(channel)[0]


async def test_calendar_pause_resume_and_progress(one, channel, clock):
    await tg.cmd_calendar(channel, OPERATOR_ID, user_id=OPERATOR_ID, text="/calendar pause 3")
    assert one.get_prefs(OWNER)["paused_until"] == "2027-01-06"
    assert await watcher.tick(clock.now) == []  # paused across every surface, immediately

    await tg.cmd_calendar(channel, OPERATOR_ID, user_id=OPERATOR_ID, text="/calendar resume")
    assert one.get_prefs(OWNER)["paused_until"] == ""

    await tg.cmd_calendar(channel, OPERATOR_ID, user_id=OPERATOR_ID, text="/calendar progress")
    assert "сделано: 0 · частично: 0 · мешает: 0 · нет данных: 1 · впереди: 0" in texts(channel)[-1]


async def test_with_no_calendar_the_hub_says_how_to_start(cal, channel):
    await tg.cmd_today(channel, OPERATOR_ID, user_id=OPERATOR_ID)

    assert "No calendar yet" in texts(channel)[-1]


# ── who may use it ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("user", "chat", "is_group"),
    [(STRANGER, STRANGER, False), (OPERATOR_ID, -100123, True), (STRANGER, -100123, True), (OPERATOR_ID, -100123, False)],
)
async def test_nobody_but_the_operator_in_their_private_chat_sees_the_agenda(one, channel, user, chat, is_group):
    await tg.cmd_today(channel, chat, user_id=user, is_group=is_group)

    assert len(texts(channel)) == 1
    assert "тестовое" not in texts(channel)[0] and "Проверка" not in texts(channel)[0]


async def test_a_card_is_never_sent_to_a_group_even_when_the_brain_is_linked_to_one(one, channel, monkeypatch):
    from navig_calendar import identity

    monkeypatch.setattr(identity, "_operator_id", lambda: -100777)  # the "operator chat" is a group
    bind_gateway(SimpleNamespace(channels={"telegram": channel}))
    message = compose.Message("briefing", "Today", ["Planned today: 1"])

    outcome = await BrainDelivery().telegram(OWNER, message, {"id": "in_1"}, one.get_prefs(OWNER))

    assert outcome.state == "unsafe" and "group or channel" in outcome.detail
    assert channel.calls == []  # nothing left the process


# ── buttons ──────────────────────────────────────────────────────────────────


async def open_item(channel) -> str:
    await tg.cmd_today(channel, OPERATOR_ID, user_id=OPERATOR_ID)
    data = channel.press("1 ·")
    await tg.handle(channel, callback(data), data)
    return data


async def test_done_from_the_card_updates_the_one_shared_state(one, channel):
    await open_item(channel)
    data = channel.press("Готово", "editMessageText")

    await tg.handle(channel, callback(data), data)

    (item,) = one.day(OWNER, DAY)
    assert item["status"] == "done"
    assert toast(channel)["text"].startswith("Готово: Проверка входа")
    assert [b["text"] for b in channel.buttons("editMessageText")][0] == "Вернуть"  # the card was redrawn


async def test_plus_30_minutes_snoozes_the_prompt_and_the_os_sees_the_time(one, channel):
    await open_item(channel)
    data = channel.press("+30", "editMessageText")

    await tg.handle(channel, callback(data), data)

    (item,) = one.day(OWNER, DAY)
    assert item["snoozed_until"] == "2027-01-04T08:30:00Z" and item["date"] == "2027-01-04"
    assert toast(channel)["text"] == "Напомню в 09:30."


async def test_move_is_a_two_step_choice_and_changes_the_day(one, channel):
    await open_item(channel)
    menu = channel.press("Перенести", "editMessageText")
    await tg.handle(channel, callback(menu), menu)
    tomorrow = channel.press("Завтра", "editMessageText")

    await tg.handle(channel, callback(tomorrow), tomorrow)

    assert one.day(OWNER, DAY) == [] and one.day(OWNER, DAY + timedelta(days=1))[0]["postponed"] == 1
    assert toast(channel)["text"] == "Перенесено на вт, 5 янв."


async def test_a_replayed_press_changes_nothing_the_second_time(one, channel):
    await open_item(channel)
    data = channel.press("Начал", "editMessageText")

    await tg.handle(channel, callback(data), data)
    revision = one.day(OWNER, DAY)[0]["revision"]
    await tg.handle(channel, callback(data), data)  # the very same callback, again

    assert one.day(OWNER, DAY)[0]["revision"] == revision
    assert toast(channel)["text"] == "Карточка устарела — показываю текущее состояние."


async def test_a_card_that_went_stale_while_the_os_changed_the_entry_does_not_overwrite_it(one, channel):
    await open_item(channel)
    skip = channel.press("Пропустить", "editMessageText")
    one.act(OWNER, one.day(OWNER, DAY)[0]["key"], "done", surface="os")  # meanwhile, in the OS

    await tg.handle(channel, callback(skip), skip)

    assert one.day(OWNER, DAY)[0]["status"] == "done"  # the OS's "done" stands
    assert "устарела" in toast(channel)["text"]


@pytest.mark.parametrize(
    "forged",
    [
        {"user": STRANGER, "chat": STRANGER},  # another person presses a copied callback
        {"user": OPERATOR_ID, "chat": -100123, "chat_type": "supergroup"},  # the card forwarded to a group
        {"user": STRANGER, "chat": OPERATOR_ID},  # somebody else, claiming the operator's chat
    ],
)
async def test_a_forged_or_forwarded_press_is_refused_and_changes_nothing(one, channel, forged):
    await open_item(channel)
    data = channel.press("Готово", "editMessageText")
    before = len(channel.calls)

    await tg.handle(channel, callback(data, **forged), data)

    assert one.day(OWNER, DAY)[0]["status"] == "planned"
    after = channel.calls[before:]
    assert [m for m, _ in after] == ["answerCallbackQuery"]  # one refusal, no card, no detail
    assert "Проверка" not in after[0][1]["text"]


async def test_an_expired_handle_and_an_invented_handle_are_refused(one, channel, clock):
    await open_item(channel)
    data = channel.press("Готово", "editMessageText")

    await tg.handle(channel, callback("cal:d:not-a-real-handle"), "cal:d:not-a-real-handle")
    clock.advance(days=8)
    await tg.handle(channel, callback(data), data)

    assert one.day(OWNER, DAY)[0]["status"] == "planned"
    assert "устарела" in toast(channel)["text"]


async def test_a_handle_cannot_be_used_to_reach_a_different_entry(one, channel):
    """The occurrence comes from the stored handle, never from the callback text."""
    import_bytes(one, calendar_text("Другое", [goal("b@x", "Другой пункт")]), "o.ics", calendar_id="new")
    await tg.cmd_today(channel, OPERATOR_ID, user_id=OPERATOR_ID)
    opened = channel.press("Проверка")  # the card for the FIRST entry
    await tg.handle(channel, callback(opened), opened)
    data = channel.press("Готово", "editMessageText")
    other = next(i for i in one.day(OWNER, DAY) if i["title"] == "Другой пункт")

    await tg.handle(channel, callback(data + ":" + other["key"]), data + ":" + other["key"])

    statuses = {i["title"]: i["status"] for i in one.day(OWNER, DAY)}
    assert statuses == {"Другой пункт": "planned", TITLE: "done"}


async def test_pause_from_a_card_holds_everything_and_resume_lifts_it(one, channel, clock):
    await tg.cmd_calendar(channel, OPERATOR_ID, user_id=OPERATOR_ID)
    menu = channel.press("Пауза")
    await tg.handle(channel, callback(menu), menu)
    week = channel.press("Неделя", "editMessageText")
    await tg.handle(channel, callback(week), week)

    assert one.get_prefs(OWNER)["paused_until"] == "2027-01-10"
    assert await watcher.tick(clock.now) == []

    resume = channel.press("Продолжить", "editMessageText")
    await tg.handle(channel, callback(resume), resume)
    assert one.get_prefs(OWNER)["paused_until"] == ""


async def test_help_me_cuts_the_entry_into_its_own_steps_and_saves_them_for_both_surfaces(one, channel):
    await open_item(channel)
    data = channel.press("Помоги", "editMessageText")

    await tg.handle(channel, callback(data), data)

    card = texts(channel, "editMessageText")[-1]
    assert "1. Открой чистый профиль." in card and "2. Затем повтори вход с тестовым ключом." in card
    prepared = one.occurrence(OWNER, one.day(OWNER, DAY)[0]["key"])["prepared_items"]
    assert [p["kind"] for p in prepared] == ["checklist"]  # the OS drawer shows the same thing


async def test_help_with_nothing_to_work_from_asks_one_question_and_invents_nothing(cal, clock, channel):
    clock.set(datetime(2027, 1, 4, 9, 0, tzinfo=PARIS))
    import_bytes(cal, calendar_text("Life", [goal("n@x", "Evening out", description="")]), "l.ics")
    await open_item(channel)
    data = channel.press("Help me", "editMessageText")

    await tg.handle(channel, callback(data), data)

    card = texts(channel, "editMessageText")[-1]
    assert "There is no description to work from." in card
    assert cal.occurrence(OWNER, cal.day(OWNER, DAY)[0]["key"])["prepared_items"] == []


# ── a proactive card and the replies to it ───────────────────────────────────


@pytest.fixture
async def briefed(one, channel, clock):
    bind_gateway(SimpleNamespace(channels={"telegram": channel}))

    class FeedOnly(BrainDelivery):
        async def feed(self, principal, type_key, message, intent):
            from navig_calendar.watcher import Outcome

            return Outcome("recorded", ref="feed-1"), True

    watcher.set_delivery(FeedOnly())
    sent = await watcher.tick(clock.now)
    assert sent[0]["state"] == "accepted"
    return sent[0]


def message(text, reply_to=None, user=OPERATOR_ID, chat=OPERATOR_ID, is_group=False):
    context = {"channel": None, "chat_id": chat, "user_id": user, "text": text, "is_group": is_group,
               "metadata": {"reply_to": reply_to} if reply_to else {}}
    return SimpleNamespace(context=context, cancel=False)


async def test_the_briefing_card_goes_to_the_private_chat_with_why_now(briefed, one, channel):
    sent = channel.last("sendMessage")

    assert sent["chat_id"] == OPERATOR_ID
    assert "<b>Сегодня, пн, 4 янв</b>" in sent["text"] and "Реалистичный первый шаг: Открой чистый профиль." in sent["text"]
    why = channel.press("Почему сейчас?")
    await tg.handle(channel, callback(why), why)
    assert "Daily briefing time (09:00)" in toast(channel)["text"]


async def test_tired_only_five_minutes_gets_one_small_step_and_keeps_the_rest(briefed, one, channel):
    event = message("Устал, есть только пять минут", reply_to=briefed["tg_message_id"])
    event.context["channel"] = channel

    await tg.on_message(event)

    assert event.cancel is True
    reply = texts(channel)[-1]
    assert "Версия на 5 минут: Открой чистый профиль." in reply
    assert "Остальное сохранено у пункта как предложение." in reply
    (item,) = one.day(OWNER, DAY)
    assert item["next_step"] == "Затем повтори вход с тестовым ключом.; Запиши результат."
    assert item["status"] == "planned"  # being tired is not progress and is not stored as a fact about the user


async def test_a_result_with_an_error_is_recorded_as_progress_and_a_blocker_separately(briefed, one, channel):
    event = message("Оба варианта проверил, со вторым ошибка", reply_to=briefed["tg_message_id"])
    event.context["channel"] = channel

    await tg.on_message(event)

    (item,) = one.day(OWNER, DAY)
    assert (item["status"], item["progress"], item["blocker"]) == ("blocked", "Оба варианта проверил", "со вторым ошибка")
    reply = texts(channel)[-1]
    assert "Записал: Оба варианта проверил" in reply and "Записал как препятствие: со вторым ошибка" in reply
    assert "Могу набросать баг-репорт" in reply
    assert "готов" not in reply.lower()  # it does not claim the release is ready


async def test_a_pasted_secret_never_reaches_a_note_or_a_card(briefed, one, channel):
    secret = "sk-" + "A1b2C3d4" * 5
    event = message(f"Проверил вход с ключом {secret}, ошибка 500", reply_to=briefed["tg_message_id"])
    event.context["channel"] = channel

    await tg.on_message(event)

    (item,) = one.day(OWNER, DAY)
    stored = " ".join([item["progress"], item["blocker"], item["note"], texts(channel)[-1]])
    assert secret not in stored and "[redacted]" in stored


async def test_ordinary_chat_is_never_swallowed_by_the_calendar(briefed, one, channel):
    for text in ("какая сегодня погода?", "напиши письмо Ивану", "спасибо"):
        event = message(text)
        event.context["channel"] = channel
        await tg.on_message(event)
        assert event.cancel is False

    assert one.day(OWNER, DAY)[0]["status"] == "planned"


async def test_a_reply_from_anyone_else_or_in_a_group_is_not_ours(briefed, one, channel):
    for kwargs in ({"user": STRANGER, "chat": STRANGER}, {"chat": -100123, "is_group": True}):
        event = message("готово", reply_to=briefed["tg_message_id"], **kwargs)
        event.context["channel"] = channel
        await tg.on_message(event)
        assert event.cancel is False

    assert one.day(OWNER, DAY)[0]["status"] == "planned"


async def test_an_ambiguous_reply_asks_which_entry_only_when_it_must(cal, clock, channel):
    clock.set(datetime(2027, 1, 4, 9, 0, tzinfo=PARIS))
    cal.set_prefs(OWNER, {"mode": "coach", "telegram": True, "language": "en"})
    import_bytes(cal, calendar_text("Work", [goal("a@x", "Write the report"), goal("b@x", "Call the bank")]), "w.ics")
    bind_gateway(SimpleNamespace(channels={"telegram": channel}))

    class FeedOnly(BrainDelivery):
        async def feed(self, principal, type_key, msg, intent):
            from navig_calendar.watcher import Outcome

            return Outcome("recorded", ref="f"), True

    watcher.set_delivery(FeedOnly())
    (sent,) = await watcher.tick(clock.now)

    vague = message("done", reply_to=sent["tg_message_id"])
    vague.context["channel"] = channel
    await tg.on_message(vague)
    assert "Which one do you mean?" in texts(channel)[-1]
    assert {i["status"] for i in cal.day(OWNER, DAY)} == {"planned"}

    named = message("done — call the bank", reply_to=sent["tg_message_id"])
    named.context["channel"] = channel
    await tg.on_message(named)
    assert {i["title"]: i["status"] for i in cal.day(OWNER, DAY)} == {"Call the bank": "done", "Write the report": "planned"}


async def test_answering_a_card_ends_the_silence_streak(briefed, one, channel):
    data = channel.press("Почему сейчас?")
    await tg.handle(channel, callback(data), data)

    assert get_store().get_intent(OWNER, briefed["id"])["answered_at"]


async def test_when_the_module_is_off_the_text_hook_claims_nothing(briefed, one, channel, monkeypatch):
    monkeypatch.setattr(tg, "_module_on", lambda: False)
    event = message("готово", reply_to=briefed["tg_message_id"])
    event.context["channel"] = channel

    await tg.on_message(event)

    assert event.cancel is False and one.day(OWNER, DAY)[0]["status"] == "planned"


async def test_done_in_the_os_redraws_the_telegram_card_that_mentioned_it(briefed, one, channel):
    key = one.day(OWNER, DAY)[0]["key"]
    one.act(OWNER, key, "done", surface="os")  # in NAVIG OS, not here

    redrawn = await tg.refresh_cards(channel, OWNER, key)

    assert redrawn == 1
    edit = channel.last("editMessageText")
    assert (edit["chat_id"], edit["message_id"]) == (OPERATOR_ID, briefed["tg_message_id"])
    assert f"✓ {TITLE} — сделано" in edit["text"]
    labels = [b["text"] for row in edit["reply_markup"]["inline_keyboard"] for b in row]
    assert not any(tg._short(TITLE) in label for label in labels)  # nothing left to press "Done" on


async def test_a_card_is_not_redrawn_once_the_chat_is_no_longer_the_owners(briefed, one, channel, monkeypatch):
    from navig_calendar import identity

    key = one.day(OWNER, DAY)[0]["key"]
    one.act(OWNER, key, "done", surface="os")
    monkeypatch.setattr(identity, "_operator_id", lambda: 7777)  # the brain was re-linked to someone else
    before = len(channel.calls)

    assert await tg.refresh_cards(channel, OWNER, key) == 0
    assert len(channel.calls) == before


# ── the Feed row ─────────────────────────────────────────────────────────────


def test_a_feed_row_about_one_entry_links_to_that_entry_and_acts_on_it(one):
    from navig_calendar.outbound import _feed_actions

    (item,) = one.day(OWNER, DAY)
    message = compose.Message("briefing", "Today", ["Planned today: 1"], focus=item)

    actions, links = _feed_actions(message, "en")

    assert links == [{"label": "Calendar", "app": "calendar", "target": "section/today", "item": item["key"]}]
    assert {a["id"] for a in actions} == {"done", "started", "snooze"}
    assert all(a["route"] == f"/calendar/occurrences/{item['key']}/act" for a in actions)


def test_a_feed_row_with_no_single_entry_opens_the_day_only():
    from navig_calendar.outbound import _feed_actions

    actions, links = _feed_actions(compose.Message("review", "Today in review", ["Done: 1"]), "en")

    assert actions == []
    assert links == [{"label": "Calendar", "app": "calendar", "target": "section/today"}]


def test_a_feed_row_about_a_planner_appointment_opens_the_day_only():
    from navig_calendar.outbound import _feed_actions

    message = compose.Message("briefing", "Today", ["Dentist"], focus={"key": "planner:42", "source": "planner"})

    actions, links = _feed_actions(message, "en")

    assert actions == []
    assert links == [{"label": "Calendar", "app": "calendar", "target": "section/today"}]
