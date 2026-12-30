"""`navig telegram send` to the operator's own chat is a NAVIG message: it is kept in the
Feed. With --kind it follows that type's switches; without, it is sent exactly as before
and a copy is recorded — so no script that reaches the phone today can be silenced."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

OPERATOR = "1001"


@pytest.fixture
def env(monkeypatch):
    from navig.notify import store

    monkeypatch.setattr(store, "_initialised", None)
    store.init_db()
    from navig.messaging import notify_operator
    from navig_telegram.commands import telegram as cmd

    monkeypatch.setattr(notify_operator, "resolve_operator_chat_id", lambda: OPERATOR)
    sent: list[tuple[str, str]] = []

    def _send(*, target, message, parse_mode="Markdown", resolve_only=False, **_kw):
        sent.append((target, message))
        return int(target)

    monkeypatch.setattr(cmd, "telegram_send", _send)
    from navig.notify import feed, prefs

    return cmd, sent, feed, prefs


def _run(cmd, *args):
    return CliRunner().invoke(cmd.telegram_app, ["send", *args])


def test_to_the_operator_without_a_kind_is_sent_as_before_and_recorded(env):
    cmd, sent, feed, _prefs = env
    res = _run(cmd, OPERATOR, "-m", "<b>SCHEMA · 2026-12-15</b>\nNothing today", "--parse-mode", "HTML")
    assert res.exit_code == 0, res.output
    assert sent == [(OPERATOR, "<b>SCHEMA · 2026-12-15</b>\nNothing today")]
    (item,) = feed.list_items()
    assert item["title"] == "SCHEMA · 2026-12-15" and item["body"] == "Nothing today"


def test_with_a_kind_the_switches_apply(env):
    cmd, sent, feed, prefs = env
    prefs.set_cell("campaign_daily", "telegram", False)
    res = _run(cmd, OPERATOR, "-m", "SCHEMA · today", "--kind", "campaign_daily")
    assert res.exit_code == 0, res.output
    assert sent == []  # switched off → NAVIG OS only
    assert feed.list_items()[0]["type"] == "campaign_daily"
    prefs.set_cell("campaign_daily", "telegram", True)
    _run(cmd, OPERATOR, "-m", "SCHEMA · tomorrow", "--kind", "campaign_daily")
    assert sent == [(OPERATOR, "SCHEMA · tomorrow")]


def test_an_unknown_kind_is_refused(env):
    cmd, sent, feed, _prefs = env
    res = _run(cmd, OPERATOR, "-m", "x", "--kind", "nope")
    assert res.exit_code == 1 and sent == [] and feed.list_items() == []


def test_another_chat_is_not_the_operators_feed(env):
    cmd, sent, feed, _prefs = env
    res = _run(cmd, "2002", "-m", "to a group")
    assert res.exit_code == 0 and sent == [("2002", "to a group")]
    assert feed.list_items() == []
