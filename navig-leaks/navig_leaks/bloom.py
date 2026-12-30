"""L4 — persistent Bloom filter for negative membership, stored inside the container.

WHY A BLOOM FILTER AT ALL, AND WHY NOT THE FTS INDEX
----------------------------------------------------
The dominant query is "is this address in the corpus?" and the dominant answer is no.
A Bloom filter answers that in one or two bit reads per hash with no page fetch, which
turns a B-tree seek (a few hundred microseconds on cold cache) into a memory read.

WHY IT IS NEVER THE SOURCE OF TRUTH
-----------------------------------
Bloom filters have false positives and no false negatives. A positive hit is therefore
followed by an exact keyed lookup; only that lookup can say "yes". A false positive costs
one wasted B-tree seek. The filter can never produce a false "found", because it never
speaks for the result.

WHY IT IS INSIDE THE CONTAINER
------------------------------
A plaintext Bloom filter leaks exactly what the encrypted index protects: an attacker can
test candidate addresses offline and read off membership with certainty in the negative
direction. Storing the shards as an ordinary table means SQLCipher encrypts them with the
same key, and the filter is useless without the container.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .container import Container

SHARD_BYTES = 1 << 20          # 1 MiB per shard row
BITS_PER_BYTE = 8
DEFAULT_BITS_PER_ITEM = 10     # ~1% false-positive rate at k=7
DEFAULT_HASHES = 7


@dataclass(slots=True)
class BloomParams:
    bit_count: int
    hashes: int
    items: int

    @property
    def shard_count(self) -> int:
        return max(1, math.ceil(self.bit_count / (SHARD_BYTES * BITS_PER_BYTE)))

    def as_dict(self) -> dict[str, Any]:
        return {
            "bit_count": self.bit_count,
            "bytes": self.bit_count // BITS_PER_BYTE,
            "hashes": self.hashes,
            "items": self.items,
            "shards": self.shard_count,
            "expected_false_positive_rate": round(
                (1 - math.exp(-self.hashes * self.items / max(self.bit_count, 1))) ** self.hashes, 5
            ),
        }


def _positions(key: bytes, params: BloomParams) -> list[int]:
    # Double hashing (Kirsch–Mitzenmacher): two 64-bit slices of the keyed digest generate
    # k positions. Keys are already HMAC output, so their bits are uniform — no need to
    # hash them again.
    h1 = int.from_bytes(key[:8], "little")
    h2 = int.from_bytes(key[8:16], "little") | 1
    return [(h1 + index * h2) % params.bit_count for index in range(params.hashes)]


def build(container: Container, *, bits_per_item: int = DEFAULT_BITS_PER_ITEM) -> BloomParams:
    """(Re)build the filter from `records.identity_key`. Safe to run at any time."""
    started = time.perf_counter()
    count = int(container.con.execute("SELECT COUNT(*) FROM records").fetchone()[0])
    if count == 0:
        params = BloomParams(bit_count=8, hashes=1, items=0)
        container.con.execute("DELETE FROM bloom_shards")
        container.con.execute(
            "INSERT INTO bloom_shards(shard, bits, item_count, bit_count) VALUES (0, ?, 0, 8)",
            (b"\x00",),
        )
        container.con.commit()
        _store_params(container, params, elapsed=time.perf_counter() - started)
        return params

    bit_count = max(8, count * max(bits_per_item, 4))
    # Round up to a whole shard so index arithmetic stays simple and every shard exists.
    shard_bits = SHARD_BYTES * BITS_PER_BYTE
    shards = math.ceil(bit_count / shard_bits)
    bit_count = shards * shard_bits
    params = BloomParams(bit_count=bit_count, hashes=DEFAULT_HASHES, items=count)

    buffers = [bytearray(SHARD_BYTES) for _ in range(shards)]
    cursor = container.con.execute("SELECT identity_key FROM records")
    while True:
        rows = cursor.fetchmany(50_000)
        if not rows:
            break
        for (key,) in rows:
            if not key:
                continue
            raw = bytes(key)
            if len(raw) < 16:
                raw = raw.ljust(16, b"\x00")
            for position in _positions(raw, params):
                buffers[position // (SHARD_BYTES * BITS_PER_BYTE)][
                    (position % (SHARD_BYTES * BITS_PER_BYTE)) // BITS_PER_BYTE
                ] |= 1 << (position % BITS_PER_BYTE)

    container.con.execute("DELETE FROM bloom_shards")
    container.con.executemany(
        "INSERT INTO bloom_shards(shard, bits, item_count, bit_count, hashes)"
        " VALUES (?,?,?,?,?)",
        [(index, bytes(buf), count, bit_count, DEFAULT_HASHES)
         for index, buf in enumerate(buffers)],
    )
    container.con.commit()
    _store_params(container, params, elapsed=time.perf_counter() - started)
    return params


def params(container: Container) -> BloomParams | None:
    row = container.con.execute(
        "SELECT bit_count, hashes, item_count FROM bloom_shards LIMIT 1"
    ).fetchone()
    if not row:
        return None
    return BloomParams(bit_count=int(row[0]), hashes=int(row[1]), items=int(row[2]))


def might_contain(container: Container, key16: bytes) -> bool | None:
    """None when no filter is built (caller must fall back to the exact index)."""
    stored = params(container)
    if stored is None:
        return None
    raw = bytes(key16).ljust(16, b"\x00")
    shard_bits = SHARD_BYTES * BITS_PER_BYTE
    by_shard: dict[int, list[int]] = {}
    for position in _positions(raw, stored):
        by_shard.setdefault(position // shard_bits, []).append(position % shard_bits)
    for shard, positions in by_shard.items():
        row = container.con.execute(
            "SELECT bits FROM bloom_shards WHERE shard=?", (shard,)
        ).fetchone()
        if not row:
            return False
        bits = bytes(row[0])
        for position in positions:
            byte_index = position // BITS_PER_BYTE
            if byte_index >= len(bits):
                return False
            if not bits[byte_index] & (1 << (position % BITS_PER_BYTE)):
                return False
    return True


def negative_lookup(container: Container, key16: bytes, digest: bytes) -> bool:
    """True when the record is definitely absent. Honours Bloom but confirms positives."""
    verdict = might_contain(container, key16)
    if verdict is False:
        return True
    row = container.con.execute(
        "SELECT 1 FROM records WHERE identity_key=? AND identity_digest=? LIMIT 1",
        (key16, digest),
    ).fetchone()
    return row is None


def _store_params(container: Container, params: BloomParams, *, elapsed: float) -> None:
    import json  # noqa: PLC0415
    from datetime import datetime, timezone  # noqa: PLC0415

    payload = {
        **params.as_dict(),
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "build_seconds": round(elapsed, 3),
    }
    container.meta_set("bloom_params", json.dumps(payload).encode())


def stats(container: Container) -> dict[str, Any] | None:
    stored = params(container)
    if stored is None:
        return None
    import json  # noqa: PLC0415

    raw = container.meta_get("bloom_params")
    data = json.loads(raw.decode()) if raw else stored.as_dict()
    current = int(container.con.execute("SELECT COUNT(*) FROM records").fetchone()[0])
    data["records_at_build"] = stored.items
    data["records_now"] = current
    data["stale"] = current > stored.items * 1.25 + 1000
    return data
