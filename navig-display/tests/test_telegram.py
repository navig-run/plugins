"""The chat surface: ownership, module gating, and staying out of messages it does not own."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig_display import control, ddc, telegram
from navig_display.model import Monitor

MONITOR = Monitor(
    index=1,
    device="\\\\.\\DISPLAY1",
    label="DELL S3422DW",
    hardware_id="DELD102",
    serial="9RYVZL3",
    primary=True,
    left=0,
    top=0,
    width=2752,
    height=1152,
    minimum=0,
    current=30,
    maximum=100,
)


class FakeChannel:
    def __init__(self):
        self.sent: list[tuple] = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))


def _event(text, *, cancel=False, is_group=False):
    return SimpleNamespace(
        cancel=cancel,
        context={"channel": None, "chat_id": 7, "user_id": 9, "text": text, "is_group": is_group},
    )


@pytest.fixture
def channel(monkeypatch):
    ch = FakeChannel()
    monkeypatch.setattr(telegram, "module_enabled", lambda: True)
    return ch


@pytest.mark.asyncio
async def test_a_phrase_it_owns_is_answered_and_stops_the_chain(channel, monkeypatch):
    outcome = control.Outcome(action="step", rows=[control.Row(MONITOR, 30)], delta=-20)
    monkeypatch.setattr(telegram.control, "run", lambda intent: outcome)
    event = _event("dim the screens")
    event.context["channel"] = channel

    await telegram.handle_message(event)

    assert event.cancel is True
    assert len(channel.sent) == 1
    chat_id, text, kwargs = channel.sent[0]
    assert chat_id == 7
    assert "Dimmed 1 display to 30%" in text
    assert kwargs["keyboard"] == telegram.keyboard()


@pytest.mark.asyncio
async def test_a_message_it_does_not_own_is_left_alone(channel):
    event = _event("tell me a joke")
    event.context["channel"] = channel

    await telegram.handle_message(event)

    assert event.cancel is False
    assert channel.sent == []


@pytest.mark.asyncio
async def test_a_group_message_never_dims_the_operators_screens(channel):
    event = _event("dim the screens", is_group=True)
    event.context["channel"] = channel

    await telegram.handle_message(event)

    assert event.cancel is False
    assert channel.sent == []


@pytest.mark.asyncio
async def test_the_module_switch_turns_the_chat_surface_off(channel, monkeypatch):
    monkeypatch.setattr(telegram, "module_enabled", lambda: False)
    event = _event("dim the screens")
    event.context["channel"] = channel

    await telegram.handle_message(event)

    assert event.cancel is False
    assert channel.sent == []


@pytest.mark.asyncio
async def test_an_unknown_target_falls_through_instead_of_hijacking_the_message(channel, monkeypatch):
    def explode(intent):
        raise control.MonitorNotFound("No monitor matches 'lights'.")

    monkeypatch.setattr(telegram.control, "run", explode)
    event = _event("dim the lights")
    event.context["channel"] = channel

    await telegram.handle_message(event)

    assert event.cancel is False
    assert channel.sent == []


@pytest.mark.asyncio
async def test_a_real_display_failure_is_reported(channel, monkeypatch):
    def explode(intent):
        raise ddc.DisplayError("Display brightness is Windows-only in this build")

    monkeypatch.setattr(telegram.control, "run", explode)
    event = _event("dim the screens")
    event.context["channel"] = channel

    await telegram.handle_message(event)

    assert event.cancel is True
    assert "Windows-only" in channel.sent[0][1]


@pytest.mark.asyncio
async def test_a_button_press_runs_the_same_action_and_confirms(channel, monkeypatch):
    outcome = control.Outcome(action="set", rows=[control.Row(MONITOR, 30)])
    monkeypatch.setattr(telegram, "_apply_button", _returning(outcome))
    answers: list[str] = []

    async def fake_answer(_channel, _query, text="", **_kwargs):
        answers.append(text)

    import navig.telegram.plugin_callbacks as plugin_callbacks

    monkeypatch.setattr(plugin_callbacks, "answer", fake_answer)
    query = {"message": {"chat": {"id": 7}}}

    await telegram.handle_callback(channel, query, "disp:set:30")

    assert answers == ["Set 1 display to 30%"]
    assert len(channel.sent) == 1
    assert "Set 1 display to 30%" in channel.sent[0][1]


def _returning(value):
    async def _call(_data):
        return value

    return _call
