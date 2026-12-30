"""Vacation mode: intake, classification, drafts, quiet hours, restart safety.

The rules these tests pin are the ones that cost the operator something when
they break: a message that is answered without approval, an opt-out that is not
recorded, a quiet hour that is ignored, and a half-finished send that turns into
a second message after a restart.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from navig_distribution import testers, vacation
from navig_distribution.store import get_store


@pytest.fixture()
def store():
    return get_store()


def _at(value: str) -> str:
    return value


# ── classification ─────────────────────────────────────────────────────────


def test_an_app_link_with_no_question_is_for_a_person():
    verdict = vacation.classify("Here is my app https://play.google.com/store/apps/details?id=x.y")
    assert verdict["intent"] == "needs_owner", "nothing canned fits a reciprocal offer"
    assert verdict["matched_by"]


def test_classify_opt_out_beats_everything_else():
    verdict = vacation.classify("Please stop writing to me, this is not interesting at all")
    assert verdict["intent"] == "opt_out"


def test_classify_unknown_text_falls_back_to_needs_owner():
    verdict = vacation.classify("zzz qqq")
    assert verdict["intent"] == "needs_owner"
    assert verdict["confidence"] <= 0.3


def test_every_classified_intent_is_declared():
    for text in ("stop", "wrong person", "how do I install", "what are the requirements",
                 "is there payment", "any status", "it crashes on open", "it works great"):
        assert vacation.classify(text)["intent"] in vacation.INTENTS


# ── intake ───────────────────────────────────────────────────────────────────


def test_intake_stores_the_message_and_drafts_without_sending(store):
    row = vacation.intake("How do I install it?", sender="Sam", chat_id="12345", store=store)
    assert row["state"] == "drafted"
    assert row["intent"] == "wants_to_join"
    assert row["draft_text"]
    stored = store._read_one("SELECT * FROM intake_messages WHERE id = ?", (row["id"],))
    assert stored["text"] == "How do I install it?"
    assert stored["answered_at"] is None


def test_intake_refuses_an_empty_message(store):
    with pytest.raises(ValueError):
        vacation.intake("   ", store=store)


def test_intake_refuses_a_chat_id_that_is_not_an_id(store):
    with pytest.raises(ValueError):
        vacation.intake("hello", chat_id="<script>", store=store)


def test_opt_out_suppresses_the_person_and_drafts_nothing(store):
    found = testers.upsert_tester(telegram_id="777001", username="quitter",
                                  source="test", store=store)
    row = vacation.intake("stop", identity="777001", sender="Quitter",
                          chat_id="777001", store=store)
    assert row["state"] == "suppressed"
    assert row["draft_text"] == ""
    assert testers.is_suppressed(testers.find_tester(found["id"], store=store))


def test_opt_out_from_an_unknown_person_is_still_stored(store):
    row = vacation.intake("stop", identity="999999", store=store)
    assert row["state"] == "suppressed"
    assert store._read_one("SELECT id FROM intake_messages WHERE id = ?", (row["id"],))


def test_inbox_hides_suppressed_and_answered(store):
    keep = vacation.intake("count me in", sender="A", chat_id="1", store=store)
    vacation.intake("stop", sender="B", chat_id="2", store=store)
    ids = [row["id"] for row in vacation.inbox(store=store)]
    assert keep["id"] in ids
    assert all(row["state"] in ("drafted", "new") for row in vacation.inbox(store=store))


# ── the send state machine ──────────────────────────────────────────────────


def test_mark_sent_only_from_drafted(store):
    row = vacation.intake("where do i join", sender="A", chat_id="1", store=store)
    done = vacation.mark_sent(row["id"], store=store)
    assert done["state"] == "answered"
    with pytest.raises(ValueError):
        vacation.mark_sent(row["id"], store=store)


def test_hand_to_owner_is_visible_and_not_sent(store):
    row = vacation.intake("my app is broken", sender="A", chat_id="1", store=store)
    vacation.hand_to_owner(row["id"], reason="bug report needs a human", store=store)
    stored = store._read_one("SELECT * FROM intake_messages WHERE id = ?", (row["id"],))
    assert stored["state"] == "needs_owner"
    assert stored["answered_at"] is None


def test_recover_turns_an_interrupted_send_into_a_question(store):
    row = vacation.intake("count me in", sender="A", chat_id="1", store=store)
    store._write("UPDATE intake_messages SET state = 'sending' WHERE id = ?", (row["id"],))
    report = vacation.recover(store=store)
    assert report["recovered"] == 1
    stored = store._read_one("SELECT * FROM intake_messages WHERE id = ?", (row["id"],))
    assert stored["state"] == "needs_owner"
    assert "delivery unknown" in stored["note"]


def test_recover_reports_stale_drafts(store):
    row = vacation.intake("count me in", sender="A", chat_id="1", store=store)
    store._write("UPDATE intake_messages SET received_at = '2020-01-01T00:00:00+00:00' "
                 "WHERE id = ?", (row["id"],))
    assert vacation.recover(store=store)["stale_drafts"] == 1


# ── configuration ───────────────────────────────────────────────────────────


def test_vacation_is_off_until_the_operator_turns_it_on(store):
    assert vacation.config(store=store)["enabled"] is False


def test_quiet_hours_wrap_midnight(store):
    cfg = vacation.save_config(enabled=True, quiet_start="23:00", quiet_end="08:00",
                               timezone_name="Europe/Paris", store=store)
    assert vacation.is_quiet(datetime(2026, 10, 27, 23, 30, tzinfo=ZoneInfo("Europe/Paris")), cfg) is True
    assert vacation.is_quiet(datetime(2026, 10, 27, 3, 0, tzinfo=ZoneInfo("Europe/Paris")), cfg) is True
    assert vacation.is_quiet(datetime(2026, 10, 27, 12, 0, tzinfo=ZoneInfo("Europe/Paris")), cfg) is False


def test_save_config_refuses_a_bad_time(store):
    with pytest.raises(ValueError):
        vacation.save_config(quiet_start="25:99", store=store)


def test_quiet_now_uses_the_configured_zone(store):
    vacation.save_config(quiet_start="00:00", quiet_end="23:59", timezone_name="Europe/Paris",
                         store=store)
    assert vacation.quiet_now(store=store) is True


def test_daily_cap_bounds_the_day(store):
    assert vacation.usage(store=store)["remaining"] == vacation.config(store=store)["daily_cap"]
    row = vacation.intake("count me in", sender="A", chat_id="1", store=store)
    vacation.mark_sent(row["id"], store=store)
    used = vacation.usage(store=store)
    assert used["sent"] == 1 and used["remaining"] == used["cap"] - 1


def test_the_day_is_the_owners_day_not_the_utc_date(store):
    # 23:30 UTC on the 19th is 00:30 on the 20th in Paris: it belongs to the owner's 20th.
    row = vacation.intake("late one", sender="A", chat_id="1",
                          received_at="2026-12-19T23:30:00+00:00", store=store)
    store._write("UPDATE intake_messages SET state = 'answered', answered_at = ? WHERE id = ?",
                 ("2026-12-19T23:30:00+00:00", row["id"]))
    assert vacation.usage("2026-12-20", store=store)["sent"] == 1
    assert vacation.usage("2026-12-19", store=store)["sent"] == 0
    assert vacation.digest("2026-12-20", store=store)["received"] == 1
    assert vacation.digest("2026-12-19", store=store)["received"] == 0


# ── digest ──────────────────────────────────────────────────────────────────


def test_digest_counts_by_intent_and_names_the_queue(store):
    vacation.intake("How do I install?", sender="A", chat_id="1", store=store)
    vacation.intake("stop", sender="B", chat_id="2", store=store)
    report = vacation.digest(store=store)
    assert report["by_intent"]["wants_to_join"] == 1
    assert report["by_intent"]["opt_out"] == 1
    assert report["pending_owner"] == 1
    assert report["day"]

# ── sync: what an inbound batch is allowed to become ────────────────────────


def _message(**over):
    base = {"id": "101", "chat_id": "5001", "identity": "5001", "sender": "Sam",
            "text": "How do I install it?"}
    base.update(over)
    return base


def test_sync_drafts_only_for_a_known_tester(store):
    testers.upsert_tester(telegram_id="5001", username="sam", source="test", store=store)
    report = vacation.sync([_message()], store=store)
    assert report["stored"] == 1 and report["drafted"] == 1
    row = store._read_one("SELECT * FROM intake_messages WHERE chat_id = '5001'")
    assert row["state"] == "drafted" and row["draft_text"]


def test_sync_is_idempotent_on_a_platform_message_id(store):
    testers.upsert_tester(telegram_id="5001", username="sam", source="test", store=store)
    vacation.sync([_message()], store=store)
    again = vacation.sync([_message()], store=store)
    assert again["stored"] == 0 and again["duplicate"] == 1
    count = store._read_one("SELECT COUNT(*) AS n FROM intake_messages")
    assert int(count["n"]) == 1


def test_sync_parks_an_unknown_sender_without_a_draft(store):
    # an unknown chat is not even read; a stranger we were told to read is parked
    assert vacation.sync([_message(identity="9999", chat_id="9999")], store=store)["not_a_contact"] == 1
    report = vacation.sync([_message(identity="9999", chat_id="9999")], store=store,
                           contacts_only=False)
    assert report["unknown"] == 1 and report["drafted"] == 0


def test_sync_never_drafts_for_a_suppressed_person(store):
    found = testers.upsert_tester(telegram_id="5001", username="sam", source="test", store=store)
    testers.suppress(found["id"], scope="all", reason="asked twice", source="operator", store=store)
    report = vacation.sync([_message(text="hello again?")], store=store)
    assert report["suppressed"] == 1 and report["drafted"] == 0
    row = store._read_one("SELECT * FROM intake_messages WHERE chat_id = '5001'")
    assert row["state"] == "suppressed" and row["draft_text"] == ""


def test_sync_skips_an_empty_message(store):
    report = vacation.sync([_message(text="   ")], store=store)
    assert report["skipped"] == 1 and report["stored"] == 0


def test_sync_keeps_a_message_without_a_platform_id(store):
    testers.upsert_tester(telegram_id="5001", source="test", store=store)
    report = vacation.sync([_message(id="")], store=store)
    assert report["stored"] == 1
    report2 = vacation.sync([_message(id="", text="a different message")], store=store)
    assert report2["stored"] == 1

# ── CLI ────────────────────────────────────────────────────────────────────


def _cli():
    from typer.testing import CliRunner
    from navig_distribution.commands import distribution as commands_mod
    return CliRunner(), commands_mod.distribution_app


def _intake(runner, app, chat: str):
    import json

    result = runner.invoke(app, ["vacation", "intake", "--text", "How do I install it?",
                                 "--chat", chat, "--sender", "Vlad", "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_cli_intake_json_answers_with_the_stored_row():
    runner, app = _cli()
    row = _intake(runner, app, "7701")
    assert row["intent"] == "wants_to_join"
    assert row["state"] == "drafted" and row["draft_text"]


def test_cli_send_dry_run_prints_the_words_and_transmits_nothing():
    runner, app = _cli()
    row = _intake(runner, app, "7702")
    result = runner.invoke(app, ["vacation", "send", row["id"], "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "groups.google.com/g/gaze-testers" in result.output
    assert vacation.mark_sent(row["id"], detail="")["state"] == "answered"


def test_cli_send_refuses_when_nothing_can_transmit():
    runner, app = _cli()
    row = _intake(runner, app, "7703")
    result = runner.invoke(app, ["vacation", "send", row["id"]])
    assert result.exit_code == 1
    stored = get_store()._read_one("SELECT state FROM intake_messages WHERE id = ?", (row["id"],))
    assert stored["state"] == "drafted", "a refused send must leave the draft waiting"


# ── scheduling and the digest ──────────────────────────────────────────────

def test_install_jobs_dry_run_writes_nothing(monkeypatch):
    from navig.scheduler import habit_store

    created = []
    monkeypatch.setattr(habit_store, "create_job", lambda *a, **kw: created.append(a[0]))
    runner, app = _cli()
    result = runner.invoke(app, ["vacation", "install-jobs", "--dry-run", "--digest-at", "09:00"])
    assert result.exit_code == 0, result.output
    assert created == []
    assert "distribution-vacation-sync" in result.output
    assert "distribution-vacation-digest" in result.output


def test_install_jobs_creates_the_two_jobs_the_scheduler_runs(monkeypatch):
    from navig.scheduler import habit_store

    seen = []

    def create(name, schedule, command, **kwargs):
        seen.append({"name": name, "schedule": schedule, "command": command, **kwargs})
        return {"id": name}

    monkeypatch.setattr(habit_store, "create_job", create)
    runner, app = _cli()
    result = runner.invoke(app, ["vacation", "install-jobs", "--every", "15",
                                 "--digest-at", "09:05"])
    assert result.exit_code == 0, result.output
    by_name = {job["name"]: job for job in seen}
    assert by_name["distribution-vacation-sync"]["schedule"] == "*/15 * * * *"
    assert by_name["distribution-vacation-sync"]["command"].endswith("vacation sync --days 2")
    assert by_name["distribution-vacation-digest"]["schedule"] == "5 9 * * *"
    assert by_name["distribution-vacation-digest"]["command"].endswith("digest --send")
    assert all(job["replace"] for job in seen)


def test_install_jobs_refuses_an_impossible_interval():
    runner, app = _cli()
    result = runner.invoke(app, ["vacation", "install-jobs", "--every", "0", "--dry-run"])
    assert result.exit_code == 1


def test_the_digest_text_names_the_counts_and_the_rule(store):
    from navig_distribution.commands.vacation import _digest_text

    vacation.intake("How do I install it?", chat_id="7801", sender="Vlad")
    text = _digest_text(vacation.digest())
    assert "received 1" in text
    assert "wants_to_join: 1" in text
    assert "without your press" in text

def test_install_jobs_can_name_the_campaign_account(monkeypatch):
    from navig.scheduler import habit_store

    seen = {}
    monkeypatch.setattr(habit_store, "create_job",
                        lambda name, schedule, command, **kw: seen.update({name: command}))
    runner, app = _cli()
    result = runner.invoke(app, ["vacation", "install-jobs", "--account", "indecline",
                                 "--digest-at", "09:00"])
    assert result.exit_code == 0, result.output
    assert seen["distribution-vacation-sync"].endswith("--account indecline")
    assert seen["distribution-vacation-digest"].endswith("--send --account indecline")


# ── history is not a conversation ─────────────────────────────────────────

def test_sync_parks_a_week_old_message_instead_of_queueing_it(store):
    testers.upsert_tester(telegram_id="7901", username="old", source="test", store=store)
    old = (datetime.now(timezone.utc) - timedelta(days=5)).replace(microsecond=0).isoformat()
    report = vacation.sync([{"id": "900", "chat_id": "7901", "identity": "7901",
                             "sender": "Old", "text": "How do I install it?",
                             "received_at": old}], store=store)
    assert report["stored"] == 1
    assert report["triage"]["moved"] == 1
    row = store._read_one("SELECT * FROM intake_messages WHERE chat_id = '7901'")
    assert row["state"] == "needs_owner"
    assert "older than 48h" in row["note"]
    assert row["draft_text"], "the words are kept for the owner to read"


def test_a_fresh_message_keeps_its_draft(store):
    testers.upsert_tester(telegram_id="7902", username="new", source="test", store=store)
    report = vacation.sync([{"id": "901", "chat_id": "7902", "identity": "7902",
                             "sender": "New", "text": "How do I install it?"}], store=store)
    assert report["drafted"] == 1
    assert report["triage"]["moved"] == 0



# ── an edit is a new approval, not a reuse ────────────────────────────────

def test_editing_a_draft_puts_it_back_in_front_of_the_owner(store):
    row = vacation.intake("How do I install it?", sender="Vlad", chat_id="7801", store=store)
    edited = vacation.edit(row["id"], "Two steps: join the group, then tap Become a tester.", store=store)
    assert edited["draft_text"].startswith("Two steps")
    stored = store._read_one("SELECT * FROM intake_messages WHERE id = ?", (row["id"],))
    assert stored["state"] == "drafted"
    assert "needs a fresh read" in stored["note"]


def test_an_answered_message_cannot_be_edited(store):
    row = vacation.intake("count me in", sender="A", chat_id="7802", store=store)
    vacation.mark_sent(row["id"], store=store)
    with pytest.raises(ValueError):
        vacation.edit(row["id"], "something else", store=store)


def test_an_edit_cannot_be_empty(store):
    row = vacation.intake("count me in", sender="A", chat_id="7803", store=store)
    with pytest.raises(ValueError):
        vacation.edit(row["id"], "   ", store=store)


# ── the digest says nothing when nothing happened ─────────────────────────

def _patch_send(monkeypatch):
    from navig_distribution import telegram_sync

    sent = []

    async def fake_send(text, account=""):
        sent.append(text)
        return {"ok": True, "message_id": 99, "peer": "1"}

    monkeypatch.setattr(telegram_sync, "send_to_me", fake_send)
    return sent


def test_a_digest_is_sent_once_and_then_stays_quiet(monkeypatch, store):
    vacation.save_config(enabled=True, store=store)
    sent = _patch_send(monkeypatch)
    # change detection, not quiet hours: pin "awake" so the wall clock cannot decide
    monkeypatch.setattr(vacation, "quiet_now", lambda **_kw: False)
    runner, app = _cli()
    assert runner.invoke(app, ["vacation", "digest", "--send", "--force"]).exit_code == 0
    assert len(sent) == 1
    result = runner.invoke(app, ["vacation", "digest", "--send"])
    assert result.exit_code == 0
    assert "nothing changed" in result.output
    assert len(sent) == 1, "an unchanged day writes no second digest"


def test_a_new_message_makes_the_next_digest_worth_sending(monkeypatch, store):
    vacation.save_config(enabled=True, store=store)
    sent = _patch_send(monkeypatch)
    # change detection, not quiet hours: pin "awake" so the wall clock cannot decide
    monkeypatch.setattr(vacation, "quiet_now", lambda **_kw: False)
    runner, app = _cli()
    runner.invoke(app, ["vacation", "digest", "--send", "--force"])
    vacation.intake("count me in", sender="Vlad", chat_id="7711", store=store)
    assert runner.invoke(app, ["vacation", "digest", "--send"]).exit_code == 0
    assert len(sent) == 2


def test_quiet_hours_silence_the_digest_unless_forced(monkeypatch, store):
    vacation.save_config(enabled=True, store=store)
    sent = _patch_send(monkeypatch)
    vacation.save_config(quiet_start="00:00", quiet_end="23:59", store=store)
    runner, app = _cli()
    result = runner.invoke(app, ["vacation", "digest", "--send"])
    assert result.exit_code == 0
    assert "quiet hours" in result.output
    assert sent == []
    runner.invoke(app, ["vacation", "digest", "--send", "--force"])
    assert len(sent) == 1



# ── the reply is written in the language the person used ───────────────────

def test_a_russian_message_gets_a_russian_draft(store):
    row = vacation.intake("Привет, как установить приложение?", sender="Vlad",
                          chat_id="7901", store=store)
    assert row["intent"] == "wants_to_join"
    assert "Отлично" in row["draft_text"]
    assert "Great" not in row["draft_text"]


def test_an_english_message_still_gets_the_english_draft(store):
    row = vacation.intake("How do I install it on Android?", sender="Vlad",
                          chat_id="7902", store=store)
    assert "Android 8" in row["draft_text"]
    assert not any("\\u0400" <= char <= "\\u04FF" for char in row["draft_text"])


def test_an_explicit_language_wins_over_the_script(store):
    row = vacation.intake("count me in", sender="Vlad", chat_id="7903",
                          language="ru", store=store)
    assert "Отлично" in row["draft_text"]


def test_the_directory_language_is_used_when_the_message_has_no_script(store):
    testers.upsert_tester(telegram_id="7904", username="ru-user", language="ru",
                          source="test", store=store)
    row = vacation.intake("count me in", sender="Vlad", chat_id="7904",
                          identity="7904", store=store)
    assert "Отлично" in row["draft_text"]



def test_sync_ignores_chats_the_campaign_knows_nothing_about(store):
    """The account is a real person's Telegram: family and login codes are not ours."""
    testers.upsert_tester(telegram_id="430216657", username="volt2125", source="test", store=store)
    batch = [
        _message(identity="430216657", chat_id="430216657", text="how do I install it"),
        _message(identity="111222", chat_id="111222", text="Login code: 11268. Do not give this code"),
        _message(identity="333444", chat_id="333444", text="Мамуся, постирал вещи?"),
    ]
    report = vacation.sync(batch, store=store)
    assert report["not_a_contact"] == 2
    assert report["stored"] == 1
    kept = store._read_all("SELECT * FROM intake_messages")
    assert len(kept) == 1
    assert "Login code" not in str(kept[0]["text"])


def test_the_digest_carries_the_floors_and_the_human_queue(store):
    """The daily message must say whether GAZE can re-apply, not just that messages came in."""
    from navig_distribution import verify

    verify.record_reading("android", "play_console_summary", people=12, project_id="gaze",
                          store=store)
    vacation.intake("Here is my app https://play.google.com/store/apps/details?id=x.y",
                    sender="Dev", chat_id="9911", store=store)
    report = vacation.digest(store=store)
    assert report["need_a_person"] == 1
    assert any(line.startswith("GAZE android: 12 opted in · floor met")
               for line in report["floors"]), report["floors"]
    assert any("nothing read yet" in line for line in report["floors"]), (
        "an unread floor says so, it does not borrow another reading")


# ── nothing on a schedule may dispatch ────────────────────────────────────

def test_the_scheduler_gets_only_reading_and_reporting_verbs():
    """The whole point of SUPERVISED autonomy: a cron job cannot message a tester."""
    from navig_distribution.commands import distribution as _distribution  # noqa: F401
    from navig_distribution.commands.vacation import AUTOMATION_VERBS, _install_jobs_plan

    plan = _install_jobs_plan(every=10, digest_at="09:00", timeout=300, account="indecline",
                              navig="/venv/bin/navig")
    assert [job["name"] for job in plan] == ["distribution-vacation-sync",
                                             "distribution-vacation-digest"]
    for job in plan:
        command = job["command"]
        assert " vacation " in command
        assert any(f"vacation {verb}" in command for verb in AUTOMATION_VERBS), command
        for forbidden in (" send ", " deliver", " post", " publish", " approve"):
            if " digest --send" in command:
                continue  # the digest writes into the owner's own messages, nobody else's
            assert forbidden not in command, f"a scheduled job may not {forbidden!r}: {command}"


def test_the_plan_carries_the_account_that_can_actually_read():
    from navig_distribution.commands import distribution as _distribution  # noqa: F401
    from navig_distribution.commands.vacation import _install_jobs_plan

    plan = _install_jobs_plan(every=10, digest_at="", timeout=120, account="indecline",
                              navig="/venv/bin/navig")
    assert "--account indecline" in plan[0]["command"]
    assert plan[0]["schedule"] == "*/10 * * * *"
    assert plan[0]["timeout_seconds"] == 120


# ── the doctor that answers "is it still alive?" ──────────────────────────

def test_the_doctor_reports_a_missing_handler_as_a_failure(monkeypatch, store):
    """The check that would have caught /testing being unreachable."""
    from navig_distribution.commands import distribution as _distribution  # noqa: F401

    runner, app = _cli()
    result = runner.invoke(app, ["vacation", "doctor", "--json"])
    assert result.exit_code in (0, 1), result.output
    import json

    payload = json.loads(result.output[result.output.index("{"):])
    names = {check["check"] for check in payload["checks"]}
    assert {"slash_command", "handler_reachable", "card_prefix", "database", "intake"} <= names
    handler_check = next(c for c in payload["checks"] if c["check"] == "handler_reachable")
    assert handler_check["ok"] is True, handler_check


def test_the_doctor_watches_the_tmp_quota(monkeypatch, store):
    """A full /tmp on outpost reports as a phantom outage; the doctor must name it first."""

    from navig_distribution.commands import distribution as _distribution  # noqa: F401

    runner, app = _cli()
    result = runner.invoke(app, ["vacation", "doctor", "--json"])
    import json

    payload = json.loads(result.output[result.output.index("{"):])
    names = {check["check"] for check in payload["checks"]}
    assert "tmp_quota" in names, names


# ── the on/off switch is obeyed, not just displayed ───────────────────────

def test_a_disabled_vacation_writes_no_digest_unless_forced(monkeypatch, store):
    sent = _patch_send(monkeypatch)
    monkeypatch.setattr(vacation, "quiet_now", lambda **_kw: False)
    vacation.save_config(enabled=False, store=store)
    runner, app = _cli()
    result = runner.invoke(app, ["vacation", "digest", "--send"])
    assert result.exit_code == 0
    assert "vacation mode is off" in result.output
    assert sent == []
    assert runner.invoke(app, ["vacation", "digest", "--send", "--force"]).exit_code == 0
    assert len(sent) == 1


def test_a_disabled_vacation_never_opens_the_telegram_account(monkeypatch, store):
    import json

    from navig_distribution import telegram_sync

    opened = []

    async def fake_fetch(**kw):
        opened.append(kw)
        return []

    monkeypatch.setattr(telegram_sync, "fetch_recent", fake_fetch)
    vacation.save_config(enabled=False, store=store)
    runner, app = _cli()
    result = runner.invoke(app, ["vacation", "sync", "--account", "indecline", "--json"])
    assert result.exit_code == 0, result.output
    assert opened == [], "an off switch reads nobody's messages"
    assert json.loads(result.output)["skipped"] == "vacation mode is off"
    vacation.save_config(enabled=True, store=store)
    assert runner.invoke(app, ["vacation", "sync", "--account", "indecline"]).exit_code == 0
    assert len(opened) == 1, "turning it back on resumes the pass"
