"""Two processes saving secrets at the same moment both succeed.

``navig social upload`` died with "database is locked" while saving a refreshed login: the
write began as a read, and SQLite refuses at once, without waiting, to turn a read into a
write when another connection has written since.
"""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from navig_vault.store import VaultStore
from navig_vault.types import VaultItemKind


def _put(store: VaultStore, label: str, blob: bytes) -> int:
    return store.put_item(new_id=f"id-{label}", label=label, kind=VaultItemKind.SECRET, provider=None,
                          encrypted_dek=b"dek", encrypted_blob=blob, metadata={})[1]


@pytest.fixture
def store(tmp_path):
    s = VaultStore(tmp_path)
    _put(s, "youtube/token", b"old")
    yield s
    s.close()


def test_a_save_waits_for_another_process_that_is_writing(store):
    other = sqlite3.connect(store.db_path(), isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    other.execute("INSERT INTO vault_audit (item_id, action, actor, ts, detail) VALUES ('x','read','t','now','')")

    def finish():
        time.sleep(0.4)
        other.execute("COMMIT")

    thread = threading.Thread(target=finish)
    thread.start()
    try:
        assert _put(store, "youtube/token", b"new") == 2
    finally:
        thread.join()
        other.close()
    assert store.get("youtube/token").encrypted_blob == b"new"


def test_no_save_is_lost_when_two_stores_write_the_same_item(store, tmp_path):
    errors: list[BaseException] = []

    def writer(n: int) -> None:
        mine = VaultStore(tmp_path)
        try:
            for i in range(15):
                _put(mine, "youtube/token", f"{n}-{i}".encode())
        except BaseException as exc:  # noqa: BLE001 — reported by the assertion below
            errors.append(exc)
        finally:
            mine.close()

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert store.get("youtube/token").version == 1 + 4 * 15
