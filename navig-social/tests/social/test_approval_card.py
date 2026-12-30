"""Approval cards: store rules, the two-tap publish, single use, expiry, binding."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest

from navig_social.social import approval_card as ac


class FakeChannel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def _api_call(self, method: str, payload: dict) -> dict:
        self.calls.append((method, payload))
        return {"ok": True}

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]


@pytest.fixture
def db(tmp_path):
    return tmp_path / "cards.db"


def _card(db, **kw) -> str:
    cid = ac.create(
        title="SCHEMA channel · TX 001",
        approve_argv=["python", "post.py", "--approve"],
        skip_argv=kw.pop("skip_argv", ["python", "post.py", "--skip"]),
        content_hash="sha256:abc",
        path=db,
        **kw,
    )
    ac.mark_sent(cid, "42", 7, True, path=db)
    return cid


def _press(channel, db, data, runs):
    async def fake_run(argv, cwd):
        runs.append(argv)
        return runs_rc.pop(0) if runs_rc else (0, "sent message 99")

    runs_rc: list = getattr(_press, "rc", [])
    orig = ac._run
    ac._run = fake_run
    async def press_and_finish():
        if data.startswith("sc:c:"):  # the two-tap flow: review first
            await ac.handle(FakeChannel(), {"id": "p"}, "sc:p:" + data[5:], path=db)
        task = await ac.handle(channel, {"id": "q"}, data, path=db)
        if task is not None:  # a claimed Skip/Publish runs off the update loop
            await task

    try:
        asyncio.run(press_and_finish())
    finally:
        ac._run = orig


def test_callback_data_fits_telegram_limit(db):
    cid = _card(db)
    for row in ac.keyboard(cid) + ac.keyboard(cid, "confirm"):
        for b in row:
            assert len(b["callback_data"].encode()) <= 64
            assert b["callback_data"].startswith(ac.PREFIX)


def test_publish_needs_a_confirming_second_tap(db):
    cid = _card(db)
    ch, runs = FakeChannel(), []
    _press(ch, db, f"sc:p:{cid}", runs)
    assert runs == []  # first tap only swaps the buttons
    assert ac.get(cid, db)["state"] == "open"
    markup = [p for m, p in ch.calls if m == "editMessageCaption"][0][
        "reply_markup"
    ]
    assert "sc:c:" in json.dumps(markup)
    _press(ch, db, f"sc:c:{cid}", runs)
    assert runs == [["python", "post.py", "--approve"]]
    card = ac.get(cid, db)
    assert card["state"] == "approved" and "sent message 99" in card["result"]
    assert "editMessageCaption" in ch.methods()  # result written on the card


def test_single_use_second_confirm_does_nothing(db):
    cid = _card(db)
    ch, runs = FakeChannel(), []
    _press(ch, db, f"sc:c:{cid}", runs)
    _press(ch, db, f"sc:c:{cid}", runs)
    assert len(runs) == 1


def test_failed_publish_reopens_for_retry(db):
    cid = _card(db)
    ch, runs = FakeChannel(), []
    _press.rc = [(1, "approval invalidated — artifact modified")]
    try:
        _press(ch, db, f"sc:c:{cid}", runs)
    finally:
        _press.rc = []
    card = ac.get(cid, db)
    assert card["state"] == "open" and "invalidated" in card["result"]


def test_publish_that_cannot_start_reopens_the_card(db, tmp_path):
    """A missing executable or cwd must not leave the claimed card stuck in 'running'."""
    cid = ac.create(
        title="t",
        approve_argv=["definitely-missing-exe-7f3a", "--approve"],
        cwd=str(tmp_path / "no-such-dir"),
        path=db,
    )
    ac.mark_sent(cid, "42", 7, False, path=db)

    async def press():
        await ac.handle(FakeChannel(), {"id": "p"}, f"sc:p:{cid}", path=db)
        task = await ac.handle(FakeChannel(), {"id": "q"}, f"sc:c:{cid}", path=db)
        if task is not None:
            await task

    asyncio.run(press())
    card = ac.get(cid, db)
    assert card["state"] == "open"
    assert "could not start" in card["result"]


def test_skip_runs_skip_command_and_closes(db):
    cid = _card(db)
    ch, runs = FakeChannel(), []
    _press(ch, db, f"sc:s:{cid}", runs)
    assert runs == [["python", "post.py", "--skip"]]
    assert ac.get(cid, db)["state"] == "skipped"
    _press(ch, db, f"sc:c:{cid}", runs)  # a publish after skip is refused
    assert len(runs) == 1


def test_expired_card_does_nothing(db):
    cid = ac.create(title="t", approve_argv=["x"], ttl=timedelta(seconds=-1), path=db)
    ac.mark_sent(cid, "42", 7, False, path=db)
    ch, runs = FakeChannel(), []
    _press(ch, db, f"sc:c:{cid}", runs)
    assert runs == [] and ac.get(cid, db)["state"] == "expired"


def test_unknown_and_malformed_presses(db):
    ch, runs = FakeChannel(), []
    _press(ch, db, "sc:c:nope", runs)
    _press(ch, db, "sc:zz", runs)
    assert runs == []
    assert all(m == "answerCallbackQuery" for m in ch.methods())


def test_studio_approval_is_bound_before_the_run(db, monkeypatch):
    seen = {}

    class Store:
        def approve(self, post_id, decided_by, content_hash):
            seen.update(post_id=post_id, by=decided_by, h=content_hash)
            raise ValueError("content changed since review")

    import navig.store.scheduled_posts as sp

    monkeypatch.setattr(sp, "get_scheduled_posts", lambda: Store())
    cid = _card(db, post_id=3)
    ch, runs = FakeChannel(), []
    _press(ch, db, f"sc:c:{cid}", runs)
    assert seen == {"post_id": 3, "by": "telegram-card", "h": "sha256:abc"}
    assert runs == []  # a refused binding never publishes
    assert ac.get(cid, db)["state"] == "open"


def test_caption_shows_post_verbatim_and_fits():
    cap = ac.compose_caption(
        "T", "<b>TRANSMISSION 001</b>\n\nhello", "2026-10-17T08:05:00Z"
    )
    assert "<b>TRANSMISSION 001</b>" in cap and "Expires 2026-10-17 08:05:00 UTC" in cap
    long = ac.compose_caption("T", "<b>x</b>" + "y" * 3000, "2026-10-17T08:05:00Z")
    assert (
        len(long) <= ac.CAPTION_LIMIT and long.count("<b>") == 1
    )  # cut text loses its tags safely


def test_create_rejects_empty_command(db):
    with pytest.raises(ValueError):
        ac.create(title="t", approve_argv=[], path=db)


@pytest.mark.parametrize(("given", "expect"), [(None, ""), ("sub", "sub")])
def test_card_cli_anchors_cwd_to_the_invocation_dir(tmp_path, monkeypatch, given, expect):
    """The command runs later in the daemon: the stored cwd must be absolute, typed-relative."""
    from typer.testing import CliRunner

    from navig_social.commands.social import social_app

    origin = tmp_path / "here"
    (origin / "sub").mkdir(parents=True)
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(origin))
    seen: dict = {}
    monkeypatch.setattr(ac, "create", lambda **kw: seen.update(kw) or "cid")
    monkeypatch.setattr(ac, "send", lambda *a, **kw: 7)
    args = ["card", "--title", "t", "--approve", '["python","post.py"]']
    if given:
        args += ["--cwd", given]
    res = CliRunner().invoke(social_app, args)
    assert res.exit_code == 0, res.output
    assert seen["cwd"] == str((origin / expect).resolve())


def test_confirmed_publish_does_not_block_the_update_loop(db, monkeypatch):
    """Polling awaits each update: handle() must return while the command still runs."""
    cid = _card(db)
    release = None

    async def slow_run(argv, cwd):
        await release.wait()
        return 0, "sent message 99"

    monkeypatch.setattr(ac, "_run", slow_run)

    async def scenario():
        nonlocal release
        release = asyncio.Event()
        ch = FakeChannel()
        await ac.handle(ch, {"id": "p"}, f"sc:p:{cid}", path=db)
        task = await asyncio.wait_for(ac.handle(ch, {"id": "q"}, f"sc:c:{cid}", path=db), 1)
        assert task is not None and not task.done()
        assert ac.get(cid, db)["state"] == "running"  # claimed: a second press is refused
        await ac.handle(ch, {"id": "q2"}, f"sc:c:{cid}", path=db)
        release.set()
        await task
        return ch

    asyncio.run(scenario())
    assert ac.get(cid, db)["state"] == "approved"
