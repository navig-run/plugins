"""Regressions from the historical PR review of the review cards and their runner."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from navig_social import card_runner
from navig_social.social import approval_card as ac
from navig_social.social import card_relay as cr


@pytest.fixture
def runner(monkeypatch, tmp_path):
    calls: list[tuple[str, dict]] = []

    def fake_api(token, method, payload=None):
        calls.append((method, payload or {}))
        if method == "getWebhookInfo":
            return {"ok": True, "result": {"url": "https://brain.example/tg/hook"}}
        if method == "getUpdates":
            return {"ok": True, "result": []}
        return {"ok": True, "result": True}

    monkeypatch.setattr(card_runner, "_api", fake_api)
    monkeypatch.setattr(card_runner, "_token", lambda: "123:abc")
    monkeypatch.setattr(card_runner, "_target", lambda: "42")
    monkeypatch.setattr(card_runner, "_local_gateway_alive", lambda: False)
    monkeypatch.setattr(card_runner, "_relay_linked", lambda: False)
    monkeypatch.setattr(card_runner, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(card_runner, "_setup_logging", lambda quiet: None)
    monkeypatch.setattr(card_runner, "_webhook_secret", lambda: "s3cret")
    return calls


def test_the_restored_webhook_keeps_its_secret(runner) -> None:
    assert card_runner.main(once=True, takeover=True) == 0
    assert runner[-1][0] == "setWebhook" and runner[-1][1]["secret_token"] == "s3cret"


def test_takeover_is_refused_when_the_webhook_cannot_be_restored(runner, monkeypatch) -> None:
    monkeypatch.setattr(card_runner, "_webhook_secret", lambda: "")
    with pytest.raises(SystemExit):
        card_runner.main(once=True, takeover=True)
    assert [m for m, _ in runner] == ["getWebhookInfo"]


def test_a_webhook_conflict_without_takeover_deletes_nothing(runner, monkeypatch) -> None:
    def fake_api(token, method, payload=None):
        runner.append((method, payload or {}))
        if method == "getWebhookInfo":
            return {"ok": False, "description": "timeout"}
        return {"ok": False, "description": "Conflict: can't use getUpdates while webhook is active"}

    monkeypatch.setattr(card_runner, "_api", fake_api)
    assert card_runner.main(once=True) == 2
    assert "deleteWebhook" not in [m for m, _ in runner]


def test_a_claimed_action_finishes_while_the_runner_polls(runner, monkeypatch) -> None:
    done: list[str] = []

    async def work():
        await asyncio.sleep(0.05)
        done.append("published")

    async def fake_dispatch(channel, target, update):
        task = asyncio.ensure_future(work())
        card_runner_tasks.append(task)
        return "callback:c"

    card_runner_tasks: list = []
    monkeypatch.setattr(card_runner, "dispatch", fake_dispatch)
    monkeypatch.setattr(card_runner, "_api", lambda t, m, p=None: {
        "ok": True, "result": [{"update_id": 1}] if m == "getUpdates" else {}})
    assert card_runner.main(once=True) == 0
    assert done == ["published"]


def test_a_failed_report_is_retried_without_running_the_action_again(runner, monkeypatch) -> None:
    monkeypatch.setattr(cr, "fetch_decisions",
                        lambda: [{"id": "c1", "action": "publish", "text": ""}])
    runs: list = []

    async def carry_out(decision, channel, path=None):
        runs.append(decision["id"])
        return "approved", "sent"

    reports: list = []

    def report(*args):
        reports.append(args)
        if len(reports) == 1:
            raise cr.RelayUnavailable("network down")

    monkeypatch.setattr(cr, "carry_out", carry_out)
    monkeypatch.setattr(cr, "report", report)
    asyncio.run(card_runner.relay_once(None))
    asyncio.run(card_runner.relay_once(None))
    assert runs == ["c1"] and reports[-1] == ("c1", "approved", "sent")
    assert json.loads(card_runner.outcomes_path().read_text(encoding="utf-8")) == {}


def test_an_in_place_edit_refreshes_the_mirror(runner, monkeypatch) -> None:
    monkeypatch.setattr(cr, "fetch_decisions",
                        lambda: [{"id": "c1", "action": "edit", "text": "new"}])

    async def carry_out(decision, channel, path=None):
        return "open", "c1"

    registered: list[str] = []
    monkeypatch.setattr(cr, "carry_out", carry_out)
    monkeypatch.setattr(cr, "register_card", lambda cid, path=None: registered.append(cid) or True)
    monkeypatch.setattr(cr, "report", lambda *a: pytest.fail("registering already reopened it"))
    asyncio.run(card_runner.relay_once(None))
    assert registered == ["c1"]


def test_media_overwritten_in_place_counts_as_changed(tmp_path) -> None:
    media = tmp_path / "art.png"
    media.write_bytes(b"old")
    card = {"media_path": str(media)}
    before = ac._fingerprint(str(media))
    assert not ac._media_changed(card, {"media": {"path": str(media)}}, before)
    media.write_bytes(b"new")
    assert ac._media_changed(card, {"media": {"path": str(media)}}, before)
    assert ac._media_changed(card, {}, before)


def test_a_top_level_media_path_reaches_the_replacement_card(tmp_path, monkeypatch) -> None:
    db = tmp_path / "cards.db"
    old_file, new_file = tmp_path / "old.png", tmp_path / "new.png"
    old_file.write_bytes(b"old")
    new_file.write_bytes(b"new")
    cid = ac.create(title="t", approve_argv=["x"], media_kind="photo",
                    media_path=str(old_file), path=db)
    sent: list[Path] = []
    monkeypatch.setattr(ac, "send", lambda card_id, *, photo=None, **kw: sent.append(photo))
    result = ac._new_version(ac.get(cid, db), {"media_path": str(new_file)}, channel=None, path=db)
    assert sent == [new_file]
    assert ac.get(result["card_id"], db)["media_path"] == str(new_file)


def test_the_daemon_hears_the_caption_reply(monkeypatch) -> None:
    from navig.core import hooks

    from navig_social import plugin

    registered: dict = {}
    monkeypatch.setattr(hooks, "register_hook", lambda name, fn: registered.setdefault(name, fn))
    monkeypatch.setattr(plugin, "_REGISTERED", False)
    plugin.register()
    assert registered["telegram:message"] is ac.handle_message
