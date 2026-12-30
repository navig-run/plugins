"""Review cards across a brain link: one bot, the brain records, the producer acts.

The brain holds a mirror of each card (tagged with the producer's device id). A press
there must never run the card's commands — it records a decision; the producer asks
for its decisions, runs them locally and settles the mirror.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from navig_social.social import approval_card as ac
from navig_social.social import card_relay as cr


class FakeChannel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def _api_call(self, method: str, payload: dict) -> dict:
        self.calls.append((method, payload))
        return {"ok": True}


class FakeRequest(dict):
    """aiohttp keeps the auth middleware's keys on the request mapping."""

    def __init__(self, body=None, device="dev-pc"):
        super().__init__()
        if device:
            self["deck_brain_device"] = device
        self._body = body

    async def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


@pytest.fixture
def producer(tmp_path):
    return tmp_path / "producer.db"


@pytest.fixture
def brain(tmp_path):
    return tmp_path / "brain.db"


def _producer_card(db, **kw) -> dict:
    cid = ac.create(
        title="SCHEMA channel · TX 006",
        approve_argv=["python", "telegram_post.py", "--approve"],
        skip_argv=["python", "telegram_post.py", "--skip"],
        edit_argv=["python", "telegram_post.py", "--apply-caption"],
        content_hash="sha256:abc",
        path=db,
        **kw,
    )
    ac.mark_sent(cid, "42", 7, True, path=db)
    return ac.get(cid, db)


def _mirror(producer, brain, origin="dev-pc") -> str:
    card = _producer_card(producer)
    cr.mirror({**card, "networks_json": None}, origin, brain)
    return card["id"]


def _press(brain, data, runs):
    async def fake_run(argv, cwd):
        runs.append(argv)
        return 0, "ran"

    orig, ac._run = ac._run, fake_run
    try:
        async def go():
            if data.startswith("sc:c:"):  # the two-tap flow: review first
                await ac.handle(FakeChannel(), {"id": "p"}, "sc:p:" + data[5:], path=brain)
            task = await ac.handle(FakeChannel(), {"id": "q"}, data, path=brain)
            if task is not None:
                await task

        asyncio.run(go())
    finally:
        ac._run = orig


def test_a_press_on_a_mirror_records_the_decision_and_runs_nothing(producer, brain):
    cid = _mirror(producer, brain)
    runs: list = []
    _press(brain, f"sc:c:{cid}", runs)
    assert runs == []  # the brain never runs the producer's commands
    assert ac.get(cid, brain)["state"] == "running"
    assert cr.decisions("dev-pc", brain) == [{"id": cid, "action": "publish", "text": ""}]

    _press(brain, f"sc:s:{cid}", runs)  # a second tap is refused, not queued twice
    assert cr.decisions("dev-pc", brain) == [{"id": cid, "action": "publish", "text": ""}]


def test_decisions_and_settle_belong_to_their_origin(producer, brain):
    cid = _mirror(producer, brain)
    _press(brain, f"sc:s:{cid}", [])
    assert cr.decisions("other-pc", brain) == []
    with pytest.raises(ValueError):
        cr.settle(cid, "other-pc", "skipped", "x", brain)
    cr.settle(cid, "dev-pc", "skipped", "skipped", brain)
    assert ac.get(cid, brain)["state"] == "skipped"
    assert cr.decisions("dev-pc", brain) == []


def test_a_failed_run_reopens_the_mirror_for_a_retry(producer, brain):
    cid = _mirror(producer, brain)
    _press(brain, f"sc:c:{cid}", [])
    cr.settle(cid, "dev-pc", "open", "exit 1: network down", brain)
    assert ac.get(cid, brain)["state"] == "open"
    _press(brain, f"sc:c:{cid}", [])
    assert cr.decisions("dev-pc", brain)[0]["action"] == "publish"


def test_a_machine_cannot_take_over_another_machines_card(producer, brain):
    card = _producer_card(producer)
    cr.mirror(card, "dev-pc", brain)
    with pytest.raises(ValueError, match="another machine"):
        cr.mirror(card, "intruder", brain)


def test_an_edit_reply_on_a_mirror_becomes_an_edit_decision(producer, brain):
    cid = _mirror(producer, brain)
    ac.set_editing(cid, True, brain)
    consumed = asyncio.run(ac.handle_reply(FakeChannel(), "42", 7, "New caption", path=brain))
    assert consumed
    assert cr.decisions("dev-pc", brain) == [{"id": cid, "action": "edit", "text": "New caption"}]


def test_the_producer_carries_out_a_publish_locally(producer, monkeypatch):
    card = _producer_card(producer)
    monkeypatch.setattr(ac, "_record_studio_approval", lambda c: None)

    async def fake_run(argv, cwd):
        assert argv[-1] == "--approve"
        return 0, "sent message 99"

    monkeypatch.setattr(ac, "_run", fake_run)
    state, result = asyncio.run(
        cr.carry_out({"id": card["id"], "action": "publish"}, FakeChannel(), producer)
    )
    assert state == "approved" and "99" in result


def test_a_local_card_still_runs_where_it_is(producer):
    # No origin (unlinked install): the press runs the command exactly as before.
    cid = _producer_card(producer)["id"]
    runs: list = []
    _press(producer, f"sc:s:{cid}", runs)
    assert runs == [["python", "telegram_post.py", "--skip"]]


async def test_routes_answer_only_linked_machines():
    resp = await cr.handle_decisions(FakeRequest({}, device=None))
    assert resp.status == 403


async def test_routes_register_decide_settle_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(ac, "db_path", lambda: tmp_path / "brain-route.db")
    card = _producer_card(tmp_path / "pc.db")
    body = {"card": {k: card.get(k) for k in cr._MIRRORED} | {"id": card["id"]}}
    resp = await cr.handle_register(FakeRequest(body))
    assert resp.status == 200, resp.body

    ac.claim(card["id"])
    cr.decide(card["id"], "skip")
    resp = await cr.handle_decisions(FakeRequest({}))
    assert json.loads(resp.body)["data"] == [{"id": card["id"], "action": "skip", "text": ""}]

    resp = await cr.handle_settle(FakeRequest({"id": card["id"], "state": "bogus"}))
    assert resp.status == 400
    resp = await cr.handle_settle(FakeRequest({"id": card["id"], "state": "skipped"}))
    assert resp.status == 200
    assert ac.get(card["id"])["state"] == "skipped"
