"""Per-key authentication for the router's public surface.

Two credentials are accepted, both secrets-at-rest:

* a **local token** minted by ``navig router keys init`` — only its SHA-256 is
  stored, in ``<data>/router/tokens.json`` (mode 0600), and it is shown once;
* an **operator token** in the NAVIG vault (``router`` by default), for a stable
  value the whole team can point a client at.

Clients send either ``Authorization: Bearer <token>`` (OpenAI style) or
``x-api-key: <token>`` (what Claude Code sends). Nothing else is accepted.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "nvr_"
TOKEN_FILE = "tokens.json"
_HEADER_NAMES = ("authorization", "x-api-key", "api-key")


class AuthManager:
    """Local tokens + the optional vault token, with no plaintext stored locally."""

    def __init__(self, data_root: Path, *, enabled: bool = True,
                 vault_ref: str = "router") -> None:
        self.data_root = Path(data_root)
        self.enabled = bool(enabled)
        self.vault_ref = vault_ref
        self._lock = threading.RLock()
        self._tokens: list[dict[str, str]] | None = None
        self._mtime: float | None = None

    # ── verification ────────────────────────────────────────────────────────

    def extract_token(self, headers: Any) -> str:
        """Pull the credential out of a request's headers (never from the URL)."""
        lowered = {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}
        for name in _HEADER_NAMES:
            raw = lowered.get(name, "").strip()
            if not raw:
                continue
            if name == "authorization":
                match = re.match(r"(?i)^bearer\s+(.+)$", raw)
                return match.group(1).strip() if match else ""
            return raw
        return ""

    def verify(self, headers: Any, *, vault_token: str = "") -> tuple[bool, str]:
        """``(allowed, method)`` — ``disabled`` / ``local`` / ``vault`` / ``missing``."""
        if not self.enabled:
            return True, "disabled"
        token = self.extract_token(headers)
        if not token:
            return False, "missing"
        digest = _digest(token)
        for record in self.tokens():
            if hmac.compare_digest(digest, str(record.get("sha256", ""))):
                return True, "local"
        if vault_token and hmac.compare_digest(token, vault_token):
            return True, "vault"
        return False, "invalid"

    def tokens(self) -> list[dict[str, str]]:
        with self._lock:
            path = self._path()
            try:
                mtime = path.stat().st_mtime_ns / 1e9
            except OSError:
                self._tokens = []
                self._mtime = None
                return []
            if self._tokens is not None and self._mtime == mtime:
                return list(self._tokens)
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.warning("router: token file unreadable (%s) — treating it as empty",
                               type(exc).__name__)
                payload = {}
            rows = payload.get("tokens") if isinstance(payload, dict) else None
            if isinstance(rows, list):
                self._tokens = [r for r in rows if isinstance(r, dict)]
            else:
                self._tokens = []
            self._mtime = mtime
            return list(self._tokens)

    # ── minting / revoking ──────────────────────────────────────────────────

    def create_token(self, label: str = "local", *,
                     replace: bool = False) -> tuple[str, dict[str, str]]:
        """Mint a token. The plaintext is returned ONCE and never stored."""
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        record = {
            "id": _digest(token)[:12],
            "label": str(label or "local").strip() or "local",
            "sha256": _digest(token),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        with self._lock:
            rows = self.tokens()
            if replace:
                rows = [r for r in rows if r.get("label") != record["label"]]
            rows.append(record)
            self._write(rows)
        return token, record

    def revoke_token(self, target: str) -> bool:
        """Revoke by token id, id prefix, or label."""
        wanted = str(target or "").strip().lower()
        if not wanted:
            return False
        with self._lock:
            rows = self.tokens()
            kept = [
                r for r in rows
                if not (
                    str(r.get("id", "")).lower().startswith(wanted)
                    or str(r.get("label", "")).lower() == wanted
                )
            ]
            if len(kept) == len(rows):
                return False
            self._write(kept)
            return True

    # ── status ──────────────────────────────────────────────────────────────

    def status(self, *, vault_token: str = "") -> dict[str, Any]:
        rows = self.tokens()
        return {
            "enabled": self.enabled,
            "local_tokens": len(rows),
            "labels": [str(r.get("label", "")) for r in rows],
            "vault_token": "present" if vault_token else "missing",
            "vault_ref": self.vault_ref,
            "file": str(self._path()),
        }

    # ── internals ───────────────────────────────────────────────────────────

    def _path(self) -> Path:
        return self.data_root / TOKEN_FILE

    def _write(self, rows: list[dict[str, str]]) -> None:
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"version": 1, "tokens": rows}, indent=2) + "\n", encoding="utf-8")
        with contextlib.suppress(OSError):  # pragma: no cover - Windows ACLs
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        self._tokens = None
        self._mtime = None


def _digest(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()
