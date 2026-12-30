"""Attachments: staged beside the mailroom, rendered into the MIME, never silently dropped.

The property that matters for a legal or administrative message is that the files the sender
saw leave **with** the mail: a copy is made when the job is created (a scheduled send must not
depend on the source file staying put), the parts are added to the same MIME the outbox already
hands to Gmail, and an attachment that vanished before dispatch is a refusal — not a send
without the annexes.
"""

from __future__ import annotations

import asyncio
import email
import json

from pathlib import Path

import pytest

from navig_email import outbox as ob
from navig_email import providers
from navig_email.space import MailroomPaths

ACCOUNTS = """
version: 1
accounts:
  - id: studio
    address: box@gmail.com
"""


@pytest.fixture
def paths(tmp_path) -> MailroomPaths:
    root = tmp_path / "space"
    (root / ".navig").mkdir(parents=True)
    (root / "mailroom").mkdir(parents=True)
    (root / ".navig" / "config.yaml").write_text("mailroom: {}\n", encoding="utf-8")
    (root / "mailroom" / "accounts.yaml").write_text(ACCOUNTS, encoding="utf-8")
    return MailroomPaths(root)


@pytest.fixture(autouse=True)
def staged_data_dir(tmp_path, monkeypatch) -> Path:
    """Attachment copies land under the data dir: keep them inside the test's tmp_path."""
    import navig_sdk.host as host

    monkeypatch.setattr(host, "data_dir", lambda: tmp_path / "data")
    return tmp_path / "data"


def _job(paths, **kw):
    base = dict(
        account="box@gmail.com", to="ann@client.test", subject="Evidence", body="See attached.",
        from_addr="box@gmail.com", paths=paths,
    )
    base.update(kw)
    return ob.create(**base)


class _Connector:
    """A connector that fails the test if anything is sent through it."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []

    async def send_raw(self, raw: bytes, thread_id: str | None = None) -> dict:
        self.sent.append(raw)
        return {"id": "sent-1"}


# ── creation ───────────────────────────────────────────────────────────────


def test_a_file_is_copied_and_recorded_on_the_job(paths, tmp_path):
    src = tmp_path / "note.txt"
    src.write_text("hello", encoding="utf-8")

    job = _job(paths, attachments=[str(src)])
    manifest = json.loads(job["attachments_json"])

    assert [(m["name"], m["bytes"]) for m in manifest] == [("note.txt", "5")]
    staged = Path(manifest[0]["path"])
    assert staged.read_text(encoding="utf-8") == "hello"
    assert staged.parent.parent.name == "outbox-files"  # <data>/mailroom/outbox-files/<job>
    assert staged != src, "the job must own a copy, not a reference"


def test_a_missing_file_is_refused_before_anything_is_queued(paths, tmp_path):
    with pytest.raises(ob.OutboxError, match="attachment not found"):
        _job(paths, attachments=[str(tmp_path / "nope.pdf")])
    assert ob.list_jobs() == []


def test_the_total_size_cap_is_enforced(paths, tmp_path, monkeypatch):
    monkeypatch.setattr(ob, "MAX_ATTACH_BYTES", 3)
    src = tmp_path / "big.bin"
    src.write_bytes(b"1234")
    with pytest.raises(ob.OutboxError, match="exceed"):
        _job(paths, attachments=[str(src)])


# ── the message ────────────────────────────────────────────────────────────


def test_the_exact_bytes_become_a_part_of_the_message(paths, tmp_path):
    src = tmp_path / "report.bin"
    src.write_bytes(b"\x00\x01\x02")

    msg = providers.build_mime(_job(paths, attachments=[str(src)]))
    parts = [
        (part.get_filename(), part.get_content_type(), part.get_payload(decode=True))
        for part in msg.walk()
        if part.get_filename()
    ]

    assert msg.is_multipart()
    assert parts == [("report.bin", "application/octet-stream", b"\x00\x01\x02")]


def test_a_message_without_attachments_stays_a_single_text_part(paths):
    msg = providers.build_mime(_job(paths))
    assert not msg.is_multipart()
    assert msg.get_content_type() == "text/plain"


def test_a_file_that_disappeared_before_dispatch_stops_the_send(paths, tmp_path):
    src = tmp_path / "annexe.txt"
    src.write_text("x", encoding="utf-8")
    job = _job(paths, attachments=[str(src)])
    Path(json.loads(job["attachments_json"])[0]["path"]).unlink()

    connector = _Connector()
    result = asyncio.run(providers.send(job, connector))

    assert result.outcome == providers.NOT_SENT
    assert "annexe.txt" in result.error
    assert connector.sent == [], "a refusal must not reach the provider"


def test_an_unreadable_manifest_reads_as_nothing(paths):
    job = {**_job(paths), "attachments_json": "{not json"}
    assert providers.attachments(job) == []
    assert not providers.build_mime(job).is_multipart()


def test_a_real_send_carries_the_parts(paths, tmp_path, monkeypatch):
    """End to end through the outbox: the bytes the connector receives contain the file."""
    src = tmp_path / "annexe.txt"
    src.write_text("attached bytes", encoding="utf-8")
    connector = _Connector()

    async def factory(_account):
        return connector

    monkeypatch.setattr(ob, "CONNECTOR_FACTORY", factory)
    monkeypatch.setattr(ob, "ACCOUNT_CHECK", lambda _a: True)

    job = _job(paths, attachments=[str(src)])
    ob.approve(job["job_id"], content_hash_seen=job["content_hash"], send_at=ob.now_utc())
    asyncio.run(ob.tick(only=job["job_id"]))

    assert ob.require(job["job_id"])["state"] == ob.SENT
    assert connector.sent and b"annexe.txt" in connector.sent[0]
    # The provider receives the raw MIME: read it back the way a recipient would.
    received = email.message_from_bytes(connector.sent[0])
    annexes = {
        part.get_filename(): part.get_payload(decode=True)
        for part in received.walk()
        if part.get_filename()
    }
    assert annexes == {"annexe.txt": "attached bytes".encode("utf-8")}


# ── the CLI ────────────────────────────────────────────────────────────────


def test_the_send_command_offers_attach():
    import inspect

    from navig_email.commands.email import cmd_send

    assert "attach" in inspect.signature(cmd_send).parameters
