"""Byte-accurate line streaming.

WHY NOT `open(path, "r")` AND BE DONE
-------------------------------------
Resume needs a byte offset that means something. `TextIOWrapper.tell()` after every line
is a syscall-heavy operation that also lies on a stream it did not open in binary mode,
and the decompressing streams (gzip/tar) do not support `tell()` at all. This reader
counts the exact bytes it consumed, so a checkpoint offset can be fed back to
`fh.seek()` and land on the same line.

It also decodes incrementally: a multi-byte UTF-8 sequence split across a 1 MiB read
boundary is buffered, not turned into U+FFFD. That is the difference between a Cyrillic
name matching and not.
"""

from __future__ import annotations

import codecs
from collections.abc import Iterator
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from collections.abc import Iterable

DEFAULT_CHUNK = 1 << 20


class LineReader:
    """Iterate decoded lines while tracking byte offset and line number exactly."""

    def __init__(
        self,
        stream: BinaryIO | Iterable[bytes],
        encoding: str = "utf-8",
        *,
        start_offset: int = 0,
        start_line: int = 0,
        chunk_size: int = DEFAULT_CHUNK,
        max_line_bytes: int = 1 << 20,
        strip_bom: bool = True,
    ) -> None:
        self._stream = stream
        self._encoding = encoding
        self._chunk_size = chunk_size
        self._max_line_bytes = max_line_bytes
        self.offset = start_offset
        self.line_number = start_line
        self._decoder = codecs.getincrementaldecoder(encoding)("replace")
        self._buffer = b""
        self._first = True
        self._strip_bom = strip_bom
        self._eof = False

    def __iter__(self) -> Iterator[str]:
        return self.lines()

    def lines(self) -> Iterator[str]:
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                raw = self._buffer[: newline + 1]
                self._buffer = self._buffer[newline + 1:]
                self.offset += len(raw)
                self.line_number += 1
                yield self._text(raw)
                continue
            if self._eof:
                if self._buffer:
                    raw, self._buffer = self._buffer, b""
                    self.offset += len(raw)
                    self.line_number += 1
                    yield self._text(raw)
                return
            if len(self._buffer) > self._max_line_bytes:
                # A "line" bigger than the cap is not a record; emit it truncated so the
                # parser can reject it, and keep going rather than buffering forever.
                raw, self._buffer = self._buffer, b""
                self.offset += len(raw)
                self.line_number += 1
                yield self._text(raw[: self._max_line_bytes])
                continue
            chunk = self._read()
            if not chunk:
                self._eof = True
                continue
            self._buffer += chunk

    def _read(self) -> bytes:
        try:
            return self._stream.read(self._chunk_size)  # type: ignore[union-attr]
        except AttributeError:
            for block in self._stream:  # type: ignore[union-attr]
                return block
            return b""

    def _text(self, raw: bytes) -> str:
        text = self._decoder.decode(raw)
        if self._first:
            self._first = False
            if self._strip_bom and text.startswith("\ufeff"):
                text = text[1:]
        # `\r\n` and lone `\r` both end a line in a corpus assembled on Windows.
        return text.rstrip("\r\n")


def count_bytes(stream: BinaryIO) -> int:
    """Size of a seekable stream without disturbing the caller's position."""
    pos = stream.tell()
    stream.seek(0, 2)
    size = stream.tell()
    stream.seek(pos)
    return size


def sample_from_reader(reader: LineReader, lines: int, byte_cap: int = 256 * 1024) -> str:
    """Pull a bounded sample for sniffing without consuming the real stream.

    Callers that need to keep reading re-open the stream rather than rewinding; see
    ingest._open_member.
    """
    collected: list[str] = []
    total = 0
    for line in reader.lines():
        collected.append(line)
        total += len(line) + 1
        if len(collected) >= lines or total >= byte_cap:
            break
    return "\n".join(collected)
