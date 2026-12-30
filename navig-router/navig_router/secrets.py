"""Lazy secret resolution — keys stay in the NAVIG vault, never in the router.

A provider stores a reference such as ``vault:anthropic``, ``vault:8696d644``
(the item id, or a unique prefix of it) or ``env:OPENAI_API_KEY``. Resolution
happens at call time, is cached for a short TTL, and never puts a value into an
exception, a log line or a CLI table.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"^[0-9a-fA-F-]{6,36}$")
_KEY_FIELDS = ("api_key", "apikey", "token", "access_token", "value", "key")


class SecretError(RuntimeError):
    """A reference could not be resolved. The message never contains a value."""

    def __init__(self, message: str, *, ref: str = "", status: str = "missing") -> None:
        super().__init__(message)
        self.ref = ref
        self.status = status


class SecretResolver:
    """Resolve key references through the vault, with a short in-process cache."""

    def __init__(self, *, backend: Any | None = None, ttl: float = 60.0) -> None:
        self._backend = backend
        self._ttl = max(0.0, float(ttl))
        self._cache: dict[str, tuple[float, str]] = {}
        self._lock = threading.RLock()

    # ── public API ──────────────────────────────────────────────────────────

    def resolve(self, ref: str, *, caller: str = "navig-router") -> str:
        ref = str(ref or "").strip()
        if not ref:
            return ""
        with self._lock:
            hit = self._cache.get(ref)
            if hit and (not self._ttl or time.monotonic() - hit[0] < self._ttl):
                return hit[1]

        kind, target = _split_ref(ref)
        if kind == "env":
            value = os.environ.get(target, "").strip()
            if not value:
                raise SecretError(
                    f"{target} is not set in the environment", ref=ref, status="missing")
        elif kind == "vault":
            value = self._from_vault(target, caller=caller)
        else:  # pragma: no cover - _split_ref only returns the two kinds above
            raise SecretError(f"unsupported key reference {ref!r}", ref=ref, status="invalid")

        if not value:
            raise SecretError(f"{ref} is not set", ref=ref, status="missing")
        with self._lock:
            if self._ttl:
                self._cache[ref] = (time.monotonic(), value)
        return value

    def status(self, ref: str) -> str:
        """``present`` | ``missing`` | ``unavailable`` | ``ambiguous`` | ``none`` (no ref)."""
        ref = str(ref or "").strip()
        if not ref:
            return "none"
        try:
            self.resolve(ref)
        except SecretError as exc:
            return exc.status
        except Exception:  # noqa: BLE001 — a probe must never raise
            return "unavailable"
        return "present"

    def invalidate(self, ref: str | None = None) -> None:
        with self._lock:
            if ref is None:
                self._cache.clear()
            else:
                self._cache.pop(ref, None)

    def vault_token(self, label: str = "router") -> str:
        """The optional operator-set router token, read from the vault."""
        try:
            return self.resolve(f"vault:{label}", caller="navig-router-auth")
        except SecretError:
            return ""

    # ── internals ───────────────────────────────────────────────────────────

    def _vault(self) -> Any:
        if self._backend is not None:
            return self._backend
        try:
            from navig.vault import get_vault  # noqa: PLC0415 — lazy by design
        except Exception as exc:  # noqa: BLE001
            raise SecretError(
                "the NAVIG vault is unavailable — install navig-vault or use env: references",
                status="unavailable",
            ) from exc
        try:
            return get_vault()
        except Exception as exc:  # noqa: BLE001
            raise SecretError("the NAVIG vault could not be opened", status="unavailable") from exc

    def _from_vault(self, target: str, *, caller: str) -> str:
        vault = self._vault()

        if _looks_like_id(target):
            value = self._by_id(vault, target, caller=caller)
            if value:
                return value
            # A provider label can look like hex; fall through to label resolution
            # instead of declaring a present key missing.

        # 1. An exact label (this is how `vault set` stores a raw secret).
        try:
            secret = vault.get_secret(target)
            value = _extract_key(_reveal(secret))
            if value:
                return value
        except KeyError:
            pass
        except SecretError:
            raise
        except Exception as exc:  # noqa: BLE001 — locked/unreadable is not "missing"
            logger.debug("router: vault label %s unreadable (%s)", target, type(exc).__name__)

        # 2. A provider-shaped credential object.
        try:
            credential = vault.get(target, caller=caller)
        except Exception:  # noqa: BLE001
            credential = None
        value = _credential_key(credential)
        if value:
            return value

        # 3. The canonical provider reader (label → profile → env fallback).
        try:
            value = _extract_key(vault.get_api_key(target, caller=caller))
        except Exception as exc:  # noqa: BLE001
            logger.debug("router: get_api_key(%s) failed (%s)", target, type(exc).__name__)
            value = ""
        return value or ""

    def _by_id(self, vault: Any, target: str, *, caller: str) -> str:
        wanted = target.replace("-", "").lower()
        try:
            credentials = list(vault.list_creds())
        except Exception:  # noqa: BLE001
            credentials = []
        matches = [
            c for c in credentials
            if str(getattr(c, "id", "")).replace("-", "").lower().startswith(wanted)
        ]
        if len(matches) > 1:
            raise SecretError(
                f"id prefix {target} matches {len(matches)} vault items — use more characters",
                ref=target,
                status="ambiguous",
            )
        if not matches:
            return ""
        credential_id = str(getattr(matches[0], "id", ""))
        try:
            credential = vault.get_by_id(credential_id, caller=caller)
        except Exception:  # noqa: BLE001
            credential = None
        return _credential_key(credential)


def _split_ref(ref: str) -> tuple[str, str]:
    if ref.startswith("env:"):
        return "env", ref[4:].strip()
    if ref.startswith(("vault:", "id:")):
        return "vault", ref.split(":", 1)[1].strip()
    return "vault", ref


def _looks_like_id(target: str) -> bool:
    cleaned = target.replace("-", "")
    return bool(_ID_RE.match(target)) and 6 <= len(cleaned) <= 32 and all(
        ch in "0123456789abcdefABCDEF" for ch in cleaned
    )


def _reveal(secret: Any) -> str:
    if secret is None:
        return ""
    if hasattr(secret, "reveal"):
        try:
            return str(secret.reveal())
        except Exception:  # noqa: BLE001
            return ""
    return str(secret)


def _credential_key(credential: Any) -> str:
    if credential is None:
        return ""
    data = getattr(credential, "data", None)
    if isinstance(data, dict):
        for field in _KEY_FIELDS:
            value = data.get(field)
            if value:
                return str(value).strip()
    for attr in _KEY_FIELDS:
        value = getattr(credential, attr, None)
        if value:
            return str(value).strip()
    return ""


def _extract_key(value: Any) -> str:
    """A vault payload may be a raw key or a JSON credential object."""
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return text
        if isinstance(payload, dict):
            for field in _KEY_FIELDS:
                candidate = payload.get(field)
                if candidate:
                    return str(candidate).strip()
            return ""
    return text
