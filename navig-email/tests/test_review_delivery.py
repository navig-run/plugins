"""Regressions from the historical PR review: delivery, sync, attachments, packaging."""

from __future__ import annotations

import asyncio
import tomllib
from pathlib import Path

from fake_gmail import FakeGmail, raw_message
from test_graph import FakeTransport, mailbox, raw_graph_message

from navig_email import notice, state as S, watch as W
from navig_email import outbox as ob
from navig_email.graph import decode_cursor, encode_cursor
from navig_email.space import MailroomPaths

PLUGIN = Path(__file__).resolve().parents[1]


def _watch(tmp_path, monkeypatch, *, delivered: bool):
    fake = FakeGmail()

    async def connector(account=None):
        return fake

    monkeypatch.setattr(W.account, "connector", connector)
    monkeypatch.setattr("navig_email.notify_compat.notify", lambda *a, **k: delivered)
    (tmp_path / "mailroom").mkdir()
    paths = MailroomPaths(tmp_path)
    asyncio.run(W.run(paths, []))  # seeds
    fake.add(raw_message(
        "m1", thread="t1", frm="Google <no-reply@accounts.google.com>", to="me@gmail.com",
        subject="Security alert", date="2026-10-20T10:00:00", labels=["INBOX"],
        body="New sign-in.",
    ))
    return fake, paths


def test_a_priority_alert_that_was_not_delivered_is_retried(tmp_path, monkeypatch) -> None:
    fake, paths = _watch(tmp_path, monkeypatch, delivered=False)
    first = asyncio.run(W.run(paths, []))
    assert first.priority == 1 and not first.cursor_advanced
    second = asyncio.run(W.run(paths, []))
    assert second.priority == 1 and second.duplicates == 0


def test_a_dry_run_claims_nothing(tmp_path, monkeypatch) -> None:
    fake, paths = _watch(tmp_path, monkeypatch, delivered=True)
    assert asyncio.run(W.run(paths, [], dry_run=True)).priority == 1
    real = asyncio.run(W.run(paths, []))
    assert real.duplicates == 0 and real.priority == 1
    message_id = fake.messages["m1"]["payload"]["headers"]
    mail_id = next(h["value"] for h in message_id if h["name"].lower() == "message-id")
    assert S.seen_message(paths, mail_id)


def test_notification_buttons_remember_the_mailbox(monkeypatch) -> None:
    from navig_email import tg

    seen: list[dict] = []
    monkeypatch.setattr("navig_email.plugin.buttons_supported", lambda: True)
    monkeypatch.setattr(tg, "button",
                        lambda label, action, args, **kw: seen.append(args) or {"text": label})
    notice.buttons({"id": "m1", "mailbox": "second@example.com"})
    seen = [args for args in seen if args]  # Close is about the card, not the email
    assert [a["account"] for a in seen] == ["second@example.com"] * len(seen) and seen

    asked: list[str | None] = []

    async def connector(account=None):
        asked.append(account)
        raise RuntimeError("stop here")

    monkeypatch.setattr("navig_email.account.connector", connector)
    asyncio.run(tg._hide(seen[-1]))
    assert asked == ["second@example.com"]


def test_graph_follows_result_pages_to_the_limit(tmp_path) -> None:
    def page(i, more=True):
        payload = {"value": [{**raw_graph_message(), "id": f"m{i}"}]}
        if more:
            payload["@odata.nextLink"] = f"https://graph.example/next{i}"
        return 200, payload

    transport = FakeTransport([page(1), page(2), page(3, more=False)])
    ids = asyncio.run(mailbox(transport, tmp_path / "s.json").iter_message_ids("", limit=500))
    assert [i["id"] for i in ids] == ["m1", "m2", "m3"]


def test_graph_delta_follows_the_continuation_url(tmp_path) -> None:
    transport = FakeTransport([
        (200, {"value": [], "@odata.nextLink": "https://graph.example/page2"}),
        (200, {"value": [], "@odata.deltaLink": "https://graph.example/delta2"}),
    ])
    box = mailbox(transport, tmp_path / "s.json")
    out = asyncio.run(box.list_history(encode_cursor("https://graph.example/page1")))
    assert [c[1] for c in transport.calls] == [
        "https://graph.example/page1", "https://graph.example/page2"]
    assert decode_cursor(out["historyId"]) == "https://graph.example/delta2"


def test_a_new_graph_mailbox_gets_a_delta_cursor(tmp_path) -> None:
    transport = FakeTransport([
        (200, {"mail": "a@example.com"}),
        (200, {"@odata.count": 1}),
        (200, {"value": [], "@odata.deltaLink": "https://graph.example/delta0"}),
    ])
    box = mailbox(transport, tmp_path / "s.json")
    profile = asyncio.run(box.get_profile())
    assert decode_cursor(profile["historyId"]) == "https://graph.example/delta0"


def test_two_attachments_with_one_name_both_survive(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("navig_sdk.host.data_dir", lambda: tmp_path / "data")
    sources = []
    for folder in ("one", "two"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "report.txt").write_text(folder, encoding="utf-8")
        sources.append(str(tmp_path / folder / "report.txt"))
    staged = ob._stage_attachments("job1", sources)
    assert [Path(s["path"]).read_text(encoding="utf-8") for s in staged] == ["one", "two"]
    assert [s["name"] for s in staged] == ["report.txt", "report.txt"]


def test_attachments_are_refused_where_they_would_be_dropped(tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from navig_email.commands.email import email_app

    file = tmp_path / "a.txt"
    file.write_text("x", encoding="utf-8")
    sent: list = []
    monkeypatch.setattr("navig_email.commands.email._legacy_send", lambda *a: sent.append(a))
    monkeypatch.setattr("navig_email.commands.email._connector", lambda: sent.append("draft"))
    base = ["send", "--to", "a@example.com", "--subject", "s", "--body", "b", "--attach", str(file)]
    monkeypatch.setattr("navig_email.account.is_connected", lambda account=None: False)
    assert CliRunner().invoke(email_app, [*base, "--yes"]).exit_code == 2
    monkeypatch.setattr("navig_email.account.is_connected", lambda account=None: True)
    assert CliRunner().invoke(email_app, [*base, "--draft"]).exit_code == 2
    assert sent == []


def test_the_worker_template_ships_inside_the_package() -> None:
    from navig_email import mailroom_edge as M

    package = Path(M.__file__).resolve().parent
    assert M.TEMPLATE_DIR.is_relative_to(package) and M.template_files()
    data = tomllib.loads((PLUGIN / "pyproject.toml").read_text(encoding="utf-8"))
    globs = data["tool"]["setuptools"]["package-data"]["navig_email"]
    shipped = {p for g in globs for p in package.glob(g) if p.is_file()}
    assert set(M.template_files()) <= shipped
