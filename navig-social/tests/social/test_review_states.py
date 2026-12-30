"""The review card says one thing per state, and a confirmation is bound to what was seen."""

from __future__ import annotations

import asyncio
import json

import pytest

from navig_social.social import approval_card as ac
from navig_social.social import card_relay as cr


class Channel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def _api_call(self, method, payload):
        self.calls.append((method, payload))
        return {"ok": True}

    def body(self) -> str:
        for _method, payload in reversed(self.calls):
            text = payload.get("caption") or payload.get("text")
            if "message_id" in payload and text:
                return text
        return ""

    def bodies(self) -> str:
        return "\n".join(str(p.get("caption") or p.get("text") or "") for _m, p in self.calls)

    def toast(self) -> str:
        return [p for m, p in self.calls if m == "answerCallbackQuery"][-1].get("text", "")

    def markup(self) -> str:
        for _method, payload in reversed(self.calls):
            if "reply_markup" in payload:
                return json.dumps(payload["reply_markup"], ensure_ascii=False)
        return ""


@pytest.fixture
def db(tmp_path):
    return tmp_path / "cards.db"


@pytest.fixture
def runs(monkeypatch):
    box = {"argv": [], "rc": (0, "")}

    async def fake(argv, cwd):
        box["argv"].append(argv)
        await asyncio.sleep(0)
        return box["rc"]

    monkeypatch.setattr(ac, "_run", fake)
    return box


def _card(db, media=None, **kw) -> str:
    kw.setdefault("preview_html", "<b>TRANSMISSION 001</b>\n\nhello")
    kw.setdefault("destination", "@example_channel")
    kw.setdefault("destination_url", "https://t.me/example_channel")
    cid = ac.create(title="SCHEMA", approve_argv=["post", "--approve"], path=db, **kw)
    ac.mark_sent(cid, "42", 7, bool(media), path=db, media=media)
    return cid


def _query(user=1, chat=42):
    return {"id": "q", "from": {"id": user}, "message": {"chat": {"id": chat}}}


def _press(ch, db, data, **who):
    async def go():
        task = await ac.handle(ch, _query(**who), data, path=db)
        if task is not None:
            await task

    asyncio.run(go())


def test_the_review_card_reads_status_first_with_one_attachment_line(db, tmp_path):
    pic = tmp_path / "secret-folder" / "shot.jpg"
    pic.parent.mkdir()
    pic.write_bytes(b"x")
    cid = _card(db, media={"kind": "photo", "name": "shot.jpg", "bytes": 3 * 1024 * 1024,
                           "path": str(pic)}, scheduled_at="2026-12-24T09:00")
    text = ac.compose_review(ac.get(cid, db))
    lines = text.splitlines()
    assert lines[0] == "🔔 <b>SCHEMA · Ready for review</b>"
    assert lines[1] == ('Telegram · <a href="https://t.me/example_channel">@example_channel</a>'
                        " · Image 3 MB")
    assert lines[2] == "<i>Awaiting approval</i>"
    assert lines[3] == "🗓 Planned 2026-12-24 09:00"
    assert "<b>TRANSMISSION 001</b>\n\nhello" in text
    assert text.count("SCHEMA") == 1 and text.count("Image") == 1
    for banned in ("secret-folder", "shot.jpg", "┄", "Posted to"):
        assert banned not in text


def test_the_review_buttons_are_review_skip_more(db):
    cid = _card(db)
    rows = ac.keyboard(cid)
    assert [b["text"] for row in rows for b in row] == ["👀 Review post", "⏭ Skip", "☰ More"]
    assert [b["callback_data"] for row in rows for b in row] == [
        f"sc:p:{cid}", f"sc:s:{cid}", f"sc:m:{cid}"]


def test_the_confirm_step_says_it_cannot_be_undone(db, runs):
    cid = _card(db)
    ch = Channel()
    _press(ch, db, f"sc:p:{cid}")
    assert "Confirm publishing" in ch.body() and "cannot be undone" in ch.body()
    assert f"sc:c:{cid}" in ch.markup() and runs["argv"] == []


@pytest.mark.parametrize("who", [{"user": 2}, {"chat": 99}])
def test_a_confirm_from_someone_or_somewhere_else_publishes_nothing(db, runs, who):
    cid = _card(db)
    ch = Channel()
    _press(ch, db, f"sc:p:{cid}")
    _press(ch, db, f"sc:c:{cid}", **who)
    assert runs["argv"] == [] and ac.get(cid, db)["state"] == "open"
    assert "Not published" in ch.toast()


def test_a_confirm_button_without_a_review_asks_for_one(db, runs):
    cid = _card(db)
    ch = Channel()
    _press(ch, db, f"sc:c:{cid}")  # a confirm keyboard left over from an older build
    assert runs["argv"] == [] and ac.get(cid, db)["state"] == "open"
    assert "Review post" in ch.toast() and f"sc:p:{cid}" in ch.markup()


@pytest.mark.parametrize("field,value", [("preview_html", "other words"),
                                         ("destination", "@other_channel")])
def test_a_changed_caption_or_destination_invalidates_the_confirmation(db, runs, field, value):
    cid = _card(db)
    ch = Channel()
    _press(ch, db, f"sc:p:{cid}")
    ac.update_fields(cid, db, **{field: value})
    _press(ch, db, f"sc:c:{cid}")
    assert runs["argv"] == [] and "changed" in ch.toast()


def test_a_replaced_attachment_is_never_published(db, runs, tmp_path):
    pic = tmp_path / "a.jpg"
    pic.write_bytes(b"reviewed")
    cid = _card(db, media={"kind": "photo", "name": "a.jpg", "bytes": 8, "path": str(pic)})
    ch = Channel()
    _press(ch, db, f"sc:p:{cid}")
    pic.write_bytes(b"swapped!")
    _press(ch, db, f"sc:c:{cid}")
    assert runs["argv"] == []
    ok, detail = asyncio.run(ac.publish(cid, channel=ch, path=db))  # the relay route too
    assert not ok and "attachment changed" in detail.lower() and runs["argv"] == []


def test_two_confirms_at_once_publish_once(db, runs):
    cid = _card(db)
    ch = Channel()
    _press(ch, db, f"sc:p:{cid}")

    async def both():
        tasks = await asyncio.gather(*[ac.handle(ch, _query(), f"sc:c:{cid}", path=db)
                                       for _ in range(2)])
        await asyncio.gather(*[t for t in tasks if t is not None])

    asyncio.run(both())
    assert len(runs["argv"]) == 1


def _publish(db, ch, cid):
    _press(ch, db, f"sc:p:{cid}")
    _press(ch, db, f"sc:c:{cid}")


def test_sending_then_accepted_without_a_receipt(db, runs):
    cid = _card(db)
    ch = Channel()
    runs["rc"] = (0, "ok")
    _publish(db, ch, cid)
    assert "Sending" in ch.bodies()
    assert "Accepted by provider" in ch.body() and "Published" not in ch.body()


@pytest.mark.parametrize("out,shown", [
    ("https://t.me/example_channel/99", 'href="https://t.me/example_channel/99"'),
    ('{"message_id": 99}', "Receipt: 99"),
    ("sent message 99", "Receipt: message 99"),
])
def test_published_needs_a_link_or_a_receipt(db, runs, out, shown):
    cid = _card(db)
    ch = Channel()
    runs["rc"] = (0, out)
    _publish(db, ch, cid)
    assert "<b>Published</b>" in ch.body() and shown in ch.body()


@pytest.mark.parametrize("rc", [(124, "timed out after 300s"), (1, "httpx.ReadTimeout"),
                                (-9, "")])
def test_an_unknown_outcome_does_not_reopen(db, runs, rc):
    cid = _card(db)
    ch = Channel()
    runs["rc"] = rc
    _publish(db, ch, cid)
    assert ac.get(cid, db)["state"] == "unknown"
    assert "Outcome unknown" in ch.body() and "Check @example_channel first" in ch.body()
    assert f"sc:u:{cid}" in ch.markup() and f"sc:k:{cid}" in ch.markup()
    assert f"sc:c:{cid}" not in ch.markup()
    _press(ch, db, f"sc:c:{cid}")  # the old confirm button
    assert len(runs["argv"]) == 1


def test_checking_the_destination_reopens_the_review_or_closes_the_card(db, runs):
    runs["rc"] = (124, "timed out")
    first, second = _card(db), _card(db)
    ch = Channel()
    _publish(db, ch, first)
    _press(ch, db, f"sc:u:{first}")
    assert ac.get(first, db)["state"] == "open" and "Awaiting approval" in ch.body()
    _press(ch, db, f"sc:c:{first}")  # still needs the two taps
    assert len(runs["argv"]) == 1
    _publish(db, ch, second)
    _press(ch, db, f"sc:k:{second}")
    assert ac.get(second, db)["state"] == "approved"
    assert "confirmed by you" in ch.body()


def test_a_local_path_in_the_command_output_is_not_shown(db, runs):
    cid = _card(db)
    ch = Channel()
    runs["rc"] = (1, r"cannot open C:\Users\someone\My Posts\post.json")
    _publish(db, ch, cid)
    assert "post.json" in ch.body() and "Users" not in ch.body()


def test_the_relay_accepts_an_unknown_outcome(db):
    cid = _card(db)
    cr.mirror({**ac.get(cid, db), "id": "m1"}, "dev1", db)
    ac.claim("m1", db)
    cr.settle("m1", "dev1", "unknown", "timed out", db)
    assert ac.get("m1", db)["state"] == "unknown"
    assert "unknown" in cr.SETTLE_STATES


def test_an_older_brain_is_told_failed_instead(monkeypatch):
    sent: list[str] = []

    def post(path, body):
        sent.append(body["state"])
        if body["state"] == "unknown":
            raise cr.RelayUnavailable("state must be a card state")

    monkeypatch.setattr(cr, "_post", post)
    cr.report("c1", "unknown", "timed out")
    assert sent == ["unknown", "failed"]


def test_a_publish_decision_after_the_operator_checked_runs_again(db, runs):
    cid = _card(db)
    ac.finish(cid, "unknown", "timed out", db)
    runs["rc"] = (0, "sent message 5")
    state, _detail = asyncio.run(
        cr.carry_out({"id": cid, "action": "publish"}, Channel(), db))
    assert state == "approved" and len(runs["argv"]) == 1


@pytest.mark.parametrize("silenced", [False, True])
def test_the_card_command_follows_the_approvals_switch(tmp_path, monkeypatch, silenced):
    """Off for Telegram: the card waits and is filed in the Feed, nothing is posted."""
    import json

    from navig.notify import feed, prefs
    from navig_social.commands.social import social_app
    from typer.testing import CliRunner

    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(tmp_path))
    monkeypatch.setattr(ac, "create", lambda **kw: "cid")
    monkeypatch.setattr(ac, "list_cards", lambda **kw: [])
    sent: list[str] = []
    monkeypatch.setattr(ac, "send", lambda card_id, **kw: sent.append(card_id) or 7)
    if silenced:
        prefs.set_cell("approval", "telegram", False)
    res = CliRunner().invoke(
        social_app, ["card", "--title", "SCHEMA", "--approve", '["x"]', "--json"]
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["message_id"] == (None if silenced else 7)
    assert sent == ([] if silenced else ["cid"])
    rows = feed.list_items(limit=5, type_key="approval")
    assert [r["title"] for r in rows] == ["SCHEMA · Ready for review"]


def test_a_refused_card_is_still_a_failure(tmp_path, monkeypatch):
    from navig_social.commands.social import social_app
    from typer.testing import CliRunner

    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(tmp_path))
    monkeypatch.setattr(ac, "create", lambda **kw: "cid")
    finished: list[tuple] = []
    monkeypatch.setattr(ac, "finish", lambda *a, **kw: finished.append(a))

    def refuse(*a, **kw):
        raise RuntimeError("chat not found")

    monkeypatch.setattr(ac, "send", refuse)
    res = CliRunner().invoke(social_app, ["card", "--title", "t", "--approve", '["x"]'])
    assert res.exit_code == 1
    assert finished and finished[0][1] == "failed"
