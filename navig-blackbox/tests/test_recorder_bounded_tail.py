"""`read_events(limit=N)` must read O(N) bytes, not the whole event stream.

The TUI dashboard and the Gateway badge call `read_events` on every refresh. It used
to `read_text().splitlines()` the entire `events.jsonl` (rotated only at 50 MB) before
taking the newest entries, which broke the resolvers' <100 ms contract on a busy recorder.
"""

from __future__ import annotations

import builtins

from navig_blackbox.recorder import BlackboxRecorder
from navig_blackbox.types import EventType


def _populate(rec: BlackboxRecorder, n: int) -> None:
    for i in range(n):
        rec.record(EventType.COMMAND, {"message": f"cmd-{i}", "pad": "x" * 200}, source="test")


def test_limited_read_returns_newest_and_reads_a_bounded_amount(tmp_path, monkeypatch):
    rec = BlackboxRecorder(tmp_path)
    _populate(rec, 5000)
    size = rec._events_path.stat().st_size

    read_bytes = 0
    real_open = builtins.open

    class _Spy:
        def __init__(self, fh):
            self._fh = fh

        def read(self, *a):
            nonlocal read_bytes
            data = self._fh.read(*a)
            read_bytes += len(data)
            return data

        def __getattr__(self, name):
            return getattr(self._fh, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._fh.__exit__(*exc)

    def spy_open(file, mode="r", *a, **kw):
        fh = real_open(file, mode, *a, **kw)
        if str(file) == str(rec._events_path) and "r" in mode:
            return _Spy(fh)
        return fh

    monkeypatch.setattr(builtins, "open", spy_open)
    # Path.read_text bypasses builtins.open; make the old full-file path visible too.
    monkeypatch.setattr(
        type(rec._events_path),
        "read_text",
        lambda self, *a, **kw: (_ for _ in ()).throw(AssertionError("full-file read")),
    )

    events = rec.read_events(limit=100)

    assert [e.payload["message"] for e in events[:3]] == ["cmd-4999", "cmd-4998", "cmd-4997"]
    assert len(events) == 100
    assert events[-1].payload["message"] == "cmd-4900"
    assert read_bytes < size / 4, (read_bytes, size)


def test_reverse_reader_handles_lines_spanning_blocks(tmp_path):
    path = tmp_path / "f.jsonl"
    lines = [f"line-{i}-" + "y" * (i % 37) for i in range(300)]
    path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))

    got = [ln for ln in BlackboxRecorder._iter_lines_reversed(path, block_size=7) if ln]

    assert got == list(reversed(lines))


def test_reverse_reader_without_trailing_newline(tmp_path):
    path = tmp_path / "f.jsonl"
    path.write_bytes(b"a\nb\nc")

    assert list(BlackboxRecorder._iter_lines_reversed(path, block_size=2)) == ["c", "b", "a"]
