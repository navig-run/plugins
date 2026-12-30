"""ReadDirectoryChangesW file watcher integration test (Windows-only)."""
from __future__ import annotations

import os
import time

import pytest

from navig_proc.native_watch import FileWatcher

pytestmark = pytest.mark.skipif(os.name != "nt", reason="ReadDirectoryChangesW is Windows-only")


def test_file_event_received(tmp_path) -> None:
    events = []
    with FileWatcher(tmp_path, events.append) as watcher:
        assert watcher.supported
        time.sleep(0.2)
        (tmp_path / "hello.txt").write_text("x", encoding="utf-8")
        deadline = time.time() + 5
        while time.time() < deadline and not events:
            time.sleep(0.05)
    assert any("hello.txt" in event.path for event in events)
