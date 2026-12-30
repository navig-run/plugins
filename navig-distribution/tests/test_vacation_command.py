"""`/vacation` in the chat: status, on, off — the one switch every vacation job reads."""

from __future__ import annotations

import asyncio

import pytest

from navig.telegram import card_transport, plugin_commands

from navig_distribution import plugin, tg_command
from navig_distribution import vacation as mode


@pytest.fixture
def sent(monkeypatch):
    cards: list = []

    async def fake_send(channel, chat_id, card, **_kw):
        cards.append(card)

    monkeypatch.setattr(card_transport, "send_card", fake_send)
    return cards


def _run(text: str, *, is_group: bool = False) -> None:
    asyncio.run(tg_command.handle_vacation(None, 1, 7, text, is_group=is_group))


@pytest.mark.parametrize(
    ("text", "action"),
    [
        ("/vacation", "status"),
        ("/vacation on", "on"),
        ("/vacation OFF", "off"),
        ("/vacation@navig_bot enable", "on"),
        ("/vacation stop", "off"),
        ("/vacation maybe", "unknown"),
    ],
)
def test_parse(text, action):
    if "@" in text:  # the dispatcher strips the bot mention; the argument still parses
        text = text.replace("@navig_bot", "")
    assert tg_command.parse(text) == action


def test_on_then_off_flips_the_switch_every_job_reads(sent):
    assert mode.config()["enabled"] is False
    _run("/vacation on")
    assert mode.config()["enabled"] is True
    assert sent[-1].meta == "on"
    _run("/vacation off")
    assert mode.config()["enabled"] is False
    assert sent[-1].meta == "off"


def test_bare_command_only_reports(sent):
    _run("/vacation")
    assert mode.config()["enabled"] is False
    assert len(sent) == 1 and sent[0].meta == "off"


def test_a_group_cannot_flip_it(sent):
    _run("/vacation on", is_group=True)
    assert mode.config()["enabled"] is False
    assert sent[-1].meta == "off"


def test_an_unknown_argument_changes_nothing(sent):
    mode.save_config(enabled=True)
    _run("/vacation sometimes")
    assert mode.config()["enabled"] is True


def test_plugin_registers_the_chat_command():
    plugin_commands.unregister("vacation")
    plugin._register_telegram_commands()
    cmd = plugin_commands.get("vacation")
    assert cmd is not None and cmd.plugin == "distribution"
    assert cmd.handler is tg_command.handle_vacation
    plugin_commands.unregister("vacation")
