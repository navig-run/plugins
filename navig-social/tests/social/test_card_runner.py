"""The card runner never takes the shared bot from the brain unless asked to.

Taking over deletes the bot's webhook: the remote brain stops receiving updates and
every message that is not a reply to a card is consumed and dropped. So the default
must leave a set webhook alone and exit.
"""

from __future__ import annotations

import pytest

from navig_social import card_runner


@pytest.fixture
def api_calls(monkeypatch, tmp_path):
    calls: list[str] = []

    def fake_api(token, method, payload=None):
        calls.append(method)
        if method == "getWebhookInfo":
            return {"ok": True, "result": {"url": "https://brain.example/tg/hook"}}
        if method == "getUpdates":
            return {"ok": True, "result": []}
        return {"ok": True, "result": True}

    monkeypatch.setattr(card_runner, "_api", fake_api)
    monkeypatch.setattr(card_runner, "_token", lambda: "123:abc")
    monkeypatch.setattr(card_runner, "_target", lambda: "42")
    monkeypatch.setattr(card_runner, "_local_gateway_alive", lambda: False)
    # polling mode under test: never read this machine's real brain link
    monkeypatch.setattr(card_runner, "_relay_linked", lambda: False)
    monkeypatch.setattr(card_runner, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(card_runner, "_webhook_secret", lambda: "s3cret")
    monkeypatch.setattr(card_runner, "_setup_logging", lambda quiet: None)
    return calls


def test_default_refuses_while_a_webhook_is_set(api_calls):
    assert card_runner.main(once=True) == 2
    assert "deleteWebhook" not in api_calls
    assert "setWebhook" not in api_calls
    assert "getUpdates" not in api_calls


def test_takeover_is_explicit_and_hands_the_webhook_back(api_calls, tmp_path):
    # the brain's webhook is remembered first, so the stop can restore it
    (tmp_path / "social_card_runner.json").write_text(
        '{"previous_webhook": "https://brain.example/tg/hook"}', encoding="utf-8"
    )
    assert card_runner.main(once=True, takeover=True) == 0
    assert api_calls.index("deleteWebhook") < api_calls.index("getUpdates")
    assert api_calls[-1] == "setWebhook"


def test_a_linked_install_relays_and_never_touches_the_bot(api_calls, monkeypatch):
    from navig_social.social import card_relay

    monkeypatch.setattr(card_runner, "_relay_linked", lambda: True)
    reported: list = []
    monkeypatch.setattr(card_relay, "fetch_decisions",
                        lambda: [{"id": "c1", "action": "skip", "text": ""}])

    async def fake_carry_out(decision, channel, path=None):
        return "skipped", "skipped"

    monkeypatch.setattr(card_relay, "carry_out", fake_carry_out)
    monkeypatch.setattr(card_relay, "report", lambda *a: reported.append(a))
    assert card_runner.main(once=True) == 0
    assert reported == [("c1", "skipped", "skipped")]
    assert api_calls == []  # no webhook read, no delete, no getUpdates


def test_relay_mode_with_the_brain_down_exits_1(api_calls, monkeypatch):
    from navig_social.social import card_relay

    monkeypatch.setattr(card_runner, "_relay_linked", lambda: True)

    def down():
        raise card_relay.RelayUnavailable("cannot reach outpost")

    monkeypatch.setattr(card_relay, "fetch_decisions", down)
    assert card_runner.main(once=True) == 1
    assert api_calls == []
