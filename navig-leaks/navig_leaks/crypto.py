"""Keyed fingerprints, key derivation and file digests.

THE ONE RULE THIS MODULE EXISTS TO ENFORCE
------------------------------------------
A sensitive value is never identified by a bare hash. `sha256("alice@example.com")` is
not a fingerprint — an attacker holding the index can enumerate every email address in
it in seconds, and rainbow tables over password space were solved in 2012. Every lookup
key here is an HMAC-SHA256 under a random 32-byte `search_key` that lives INSIDE the
encrypted container: without the container key the digests are unlinkable noise.

Two lengths come out of one HMAC:
  * `key16`  — 128 bits, indexed. Collision-resistant for search.
  * `digest32` — the full 256 bits, compared for equality.
The final equality check never trusts `key16` alone (spec §5).

Email/username and password take SEPARATE paths on purpose:
  * identity values are normalized (case-folded, trimmed, domain lowercased) because
    `Alice@Example.COM` and `alice@example.com` are the same identity;
  * password bytes are byte-exact — `Passw0rd` and `passw0rd` are different secrets and
    collapsing them would produce a false "your password is exposed" answer.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from pathlib import Path

from .errors import KdfError

SEARCH_KEY_BYTES = 32
KEY16_BYTES = 16
DIGEST_BYTES = 32

_SEP = b"\x1f"

# Domain separation for the KDF: an Argon2id key derived for a container is not usable
# for anything else even if the same passphrase is reused.
KDF_SALT_BYTES = 16


def new_search_key() -> bytes:
    """A fresh container search key. Generated once at `init`, stored in `meta`."""
    return secrets.token_bytes(SEARCH_KEY_BYTES)


def fingerprint(search_key: bytes, kind: str, value: str | bytes) -> tuple[bytes, bytes]:
    """Return (key16, digest32) for a value under a domain-separated kind."""
    if len(search_key) != SEARCH_KEY_BYTES:
        raise KdfError(f"search key must be {SEARCH_KEY_BYTES} bytes, got {len(search_key)}")
    raw = value.encode("utf-8", "surrogatepass") if isinstance(value, str) else bytes(value)
    mac = hmac.new(search_key, kind.encode("utf-8") + _SEP + raw, hashlib.sha256).digest()
    return mac[:KEY16_BYTES], mac


def identity_keys(search_key: bytes, kind: str, normalized: str) -> tuple[bytes, bytes]:
    return fingerprint(search_key, f"identity:{kind}", normalized)


def password_keys(search_key: bytes, raw_password: str | bytes) -> tuple[bytes, bytes]:
    """Byte-exact: no case folding, no trimming. A password is not a name."""
    return fingerprint(search_key, "password", raw_password)


def domain_keys(search_key: bytes, normalized_domain: str) -> tuple[bytes, bytes]:
    return fingerprint(search_key, "domain", normalized_domain)


def password_digest_sha256(raw_password: str | bytes) -> bytes:
    """Unkeyed SHA-256 of the password, for matching published hash dumps.

    Stored only when the source line already contained a hash. It is NOT a search key:
    it exists so a `--hash-stdin` check can answer "this exact hash appears" without
    the container ever holding the preimage.
    """
    raw = raw_password.encode("utf-8", "surrogatepass") if isinstance(raw_password, str) else raw_password
    return hashlib.sha256(raw).digest()


def sha256_file(path: Path, *, limit: int | None = None, chunk: int = 1 << 20) -> bytes:
    """Streaming digest of a file (or its first `limit` bytes). Constant memory."""
    h = hashlib.sha256()
    remaining = limit
    with path.open("rb") as fh:
        while True:
            want = chunk if remaining is None else min(chunk, remaining)
            if want <= 0:
                break
            block = fh.read(want)
            if not block:
                break
            h.update(block)
            if remaining is not None:
                remaining -= len(block)
    return h.digest()


def sha256_bytes(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def query_fingerprint(search_key: bytes, query_text: str) -> bytes:
    """What the audit table stores instead of the query.

    Keyed, so the audit trail cannot be brute-forced back into "which address did the
    operator search for" by anyone who gets the container without the key.
    """
    return hmac.new(search_key, b"audit:query" + _SEP + query_text.encode("utf-8", "surrogatepass"),
                    hashlib.sha256).digest()


# ── Argon2id (opt-in KDF mode) ──────────────────────────────────────────────


def argon2_params() -> dict[str, int]:
    """Cost parameters. 64 MiB / t=3 / p=4 is the current OWASP-recommended floor for
    Argon2id used as a password KDF; it is benchmarked in scripts/bench.py."""
    return {"memory_cost": 65536, "time_cost": 3, "parallelism": 4, "hash_len": 32}


def derive_argon2id_key(passphrase: bytes, salt: bytes, **overrides: int) -> bytes:
    if len(salt) < KDF_SALT_BYTES:
        raise KdfError("Argon2id salt must be at least 16 bytes")
    if not passphrase:
        raise KdfError("empty passphrase")
    params = argon2_params()
    params.update(overrides)
    try:
        from argon2.low_level import Type, hash_secret_raw  # noqa: PLC0415
    except Exception as exc:  # pragma: no cover - dependency is declared
        raise KdfError(f"argon2-cffi is required for --kdf argon2id: {exc}") from exc
    return hash_secret_raw(
        secret=passphrase,
        salt=salt,
        time_cost=params["time_cost"],
        memory_cost=params["memory_cost"],
        parallelism=params["parallelism"],
        hash_len=params["hash_len"],
        type=Type.ID,
    )


def new_salt() -> bytes:
    return os.urandom(KDF_SALT_BYTES)


def constant_time_eq(a: bytes, b: bytes) -> bool:
    return hmac.compare_digest(a, b)


def lock_memory(data: bytes) -> bool:
    """Best-effort `mlock`/`VirtualLock` of the key's pages. Returns True when locked.

    WHAT THIS DOES AND DOES NOT DO: it keeps the pages out of the page file while the
    process holds them, which is the one part of "the key is in RAM" an application can
    actually control. It does not stop a debugger, a crash dump, or another process with
    the same privileges from reading them, and it is bounded by the OS lock limit
    (VirtualLock's working-set quota on Windows, RLIMIT_MEMLOCK on Linux). Failure is
    reported, never fatal.
    """
    if not data:
        return False
    try:
        import ctypes  # noqa: PLC0415

        if hasattr(ctypes, "windll"):
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.VirtualLock.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            kernel32.VirtualLock.restype = ctypes.c_bool
            buffer = ctypes.create_string_buffer(bytes(data), len(data))
            return bool(kernel32.VirtualLock(ctypes.cast(buffer, ctypes.c_void_p), len(data)))
        libc = ctypes.CDLL(None, use_errno=True)
        buffer = ctypes.create_string_buffer(bytes(data), len(data))
        return libc.mlock(ctypes.cast(buffer, ctypes.c_void_p), len(data)) == 0
    except Exception:
        return False


def unlock_memory(data: bytes) -> None:
    if not data:
        return
    try:
        import ctypes  # noqa: PLC0415

        if hasattr(ctypes, "windll"):
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.VirtualUnlock.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            kernel32.VirtualUnlock.restype = ctypes.c_bool
            buffer = ctypes.create_string_buffer(bytes(data), len(data))
            kernel32.VirtualUnlock(ctypes.cast(buffer, ctypes.c_void_p), len(data))
            return
        libc = ctypes.CDLL(None, use_errno=True)
        buffer = ctypes.create_string_buffer(bytes(data), len(data))
        libc.munlock(ctypes.cast(buffer, ctypes.c_void_p), len(data))
    except Exception:
        pass


def wipe(buf: bytearray | None) -> None:
    """Best-effort zeroing of an in-memory key copy.

    Documented limit: Python may already have copied the bytes (interning, GC moves,
    the C API); this shortens the window, it does not prove erasure.
    """
    if buf is None:
        return
    for i in range(len(buf)):
        buf[i] = 0
