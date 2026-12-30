"""Request log and aggregates — redacted at the door, honest at the edge.

Two files under ``<data>/router``:

* ``requests.jsonl`` — one line per request: model, target, status, latency,
  tokens, cost, attempts. Never a prompt, a completion, a header or a key; error
  text is scrubbed through :func:`navig_router.redact.redact_text`.
* ``stats.json`` — per-provider / per-model / per-alias counters plus a capped
  latency sample list, which is what ``lowest-latency`` ranks on.

The store is process-local and thread-safe: one small atomic write per request.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from .redact import redact_mapping, redact_text

logger = logging.getLogger(__name__)

LOG_FILE = "requests.jsonl"
STATS_FILE = "stats.json"
STATS_VERSION = 1


class StatsStore:
    def __init__(self, data_root: Path | str, *, max_entries: int = 5000,
                 latency_samples: int = 256) -> None:
        self.data_root = Path(data_root)
        self.max_entries = max(50, int(max_entries))
        self.latency_samples = max(8, int(latency_samples))
        self._lock = threading.RLock()
        self._state: dict[str, Any] = self._load()
        self._log_lines = self._count_log_lines()

    # ── write ───────────────────────────────────────────────────────────────

    def record(self, record: dict[str, Any]) -> dict[str, Any]:
        """Redact, append to the log and fold into the aggregates."""
        clean = redact_mapping(dict(record))
        clean.setdefault("ts", _now())
        with self._lock:
            self._append(clean)
            self._fold(clean)
            self._save()
        return clean

    def next_round_robin(self, key: str, size: int) -> int:
        """A persisted rotation counter, so a restart does not pin one provider."""
        if size <= 1:
            return 0
        with self._lock:
            counters = self._state.setdefault("rr", {})
            value = int(counters.get(key, 0))
            counters[key] = (value + 1) % size
            self._save()
            return value % size

    # ── read ────────────────────────────────────────────────────────────────

    def summary(self) -> dict[str, Any]:
        with self._lock:
            state = json.loads(json.dumps(self._state))
        totals = dict(state.get("totals") or {})
        totals["cost_usd"] = round(float(totals.get("cost_usd", 0.0)), 6)
        return {
            "totals": totals,
            "providers": {
                pid: _derived(row) for pid, row in (state.get("providers") or {}).items()
            },
            "models": {mid: _derived(row) for mid, row in (state.get("models") or {}).items()},
            "aliases": {aid: _derived(row) for aid, row in (state.get("aliases") or {}).items()},
            "updated_at": state.get("updated_at"),
        }

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        path = self.data_root / LOG_FILE
        if not path.exists():
            return []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in reversed(lines[-max(1, limit):]):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
        return out

    def latency_ms(self, provider: str, model: str) -> float | None:
        bucket = (self._state.get("models") or {}).get(f"{provider}/{model}")
        if not isinstance(bucket, dict):
            return None
        return _mean_latency(bucket.get("latency_ms") or {})

    def model_metrics(self, provider: str, model: str) -> dict[str, Any]:
        """One model's counters in a single locked read (for scoring)."""
        bucket = (self._state.get("models") or {}).get(f"{provider}/{model}")
        if not isinstance(bucket, dict):
            return {"requests": 0, "errors": 0, "latency_ms": None}
        return {
            "requests": int(bucket.get("requests", 0) or 0),
            "errors": int(bucket.get("errors", 0) or 0),
            "latency_ms": _mean_latency(bucket.get("latency_ms") or {}),
        }

    def spend_today(self, day: str | None = None) -> float:
        """Spend recorded for one UTC day (today by default)."""
        with self._lock:
            daily = self._state.get("daily") or {}
            return round(float(daily.get(day or day_key(), 0.0) or 0.0), 8)

    def flush(self) -> None:
        with self._lock:
            self._save()

    # ── internals ───────────────────────────────────────────────────────────

    def _load(self) -> dict[str, Any]:
        path = self.data_root / STATS_FILE
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
        if not isinstance(payload, dict) or payload.get("version") != STATS_VERSION:
            payload = {
                "version": STATS_VERSION,
                "totals": {"requests": 0, "errors": 0, "prompt_tokens": 0,
                           "completion_tokens": 0, "cost_usd": 0.0},
                "providers": {},
                "models": {},
                "aliases": {},
                "daily": {},
                "rr": {},
            }
        for key in ("totals", "providers", "models", "aliases", "daily", "rr"):
            payload.setdefault(key, {})
        return payload

    def _fold(self, record: dict[str, Any]) -> None:
        ok = str(record.get("status") or "error") == "ok"
        latency = int(record.get("latency_ms") or 0)
        prompt = int(record.get("prompt_tokens") or 0)
        completion = int(record.get("completion_tokens") or 0)
        cost = float(record.get("cost_usd") or 0.0)
        provider = str(record.get("provider") or "unknown")
        model = str(record.get("model") or "unknown")
        alias = record.get("alias") or record.get("requested_model") or "direct"

        totals = self._state.setdefault("totals", {})
        _bump(totals, record, ok, latency, prompt, completion, cost,
              add_latency=False)
        for table, key in (
            ("providers", provider),
            ("models", f"{provider}/{model}"),
            ("aliases", str(alias)),
        ):
            bucket = self._state.setdefault(table, {}).setdefault(key, {})
            _bump(bucket, record, ok, latency, prompt, completion, cost,
                  samples=self.latency_samples)
        self._bump_daily(record, cost)
        self._state["updated_at"] = _now()

    def _bump_daily(self, record: dict[str, Any], cost: float) -> None:
        """Fold spend into a UTC-day ledger, capped at ~13 months of keys."""
        daily = self._state.setdefault("daily", {})
        day = str(record.get("ts") or "")[:10] or day_key()
        daily[day] = round(float(daily.get(day, 0.0) or 0.0) + cost, 8)
        if len(daily) > 400:
            for stale in sorted(daily)[:-400]:
                daily.pop(stale, None)

    def _save(self) -> None:
        self.data_root.mkdir(parents=True, exist_ok=True)
        path = self.data_root / STATS_FILE
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def _append(self, record: dict[str, Any]) -> None:
        path = self.data_root / LOG_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        self._log_lines += 1
        if self._log_lines > self.max_entries + 100:
            self._trim_log()

    def _trim_log(self) -> None:
        path = self.data_root / LOG_FILE
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        keep = lines[-self.max_entries:]
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
        os.replace(tmp, path)
        self._log_lines = len(keep)

    def _count_log_lines(self) -> int:
        path = self.data_root / LOG_FILE
        try:
            with path.open("rb") as handle:
                return sum(1 for _ in handle)
        except OSError:
            return 0


def _bump(bucket: dict[str, Any], record: dict[str, Any], ok: bool, latency: int,
          prompt: int, completion: int, cost: float, *, samples: int = 0,
          add_latency: bool = True) -> None:
    bucket["requests"] = int(bucket.get("requests", 0)) + 1
    bucket["errors"] = int(bucket.get("errors", 0)) + (0 if ok else 1)
    bucket["prompt_tokens"] = int(bucket.get("prompt_tokens", 0)) + prompt
    bucket["completion_tokens"] = int(bucket.get("completion_tokens", 0)) + completion
    bucket["cost_usd"] = round(float(bucket.get("cost_usd", 0.0)) + cost, 8)
    bucket["last_used"] = record.get("ts") or _now()
    if add_latency:
        stats = bucket.setdefault("latency_ms", {"count": 0, "sum": 0.0, "samples": []})
        stats["count"] = int(stats.get("count", 0)) + 1
        stats["sum"] = float(stats.get("sum", 0.0)) + float(latency)
        rows = stats.setdefault("samples", [])
        rows.append(int(latency))
        if samples and len(rows) > samples:
            del rows[: len(rows) - samples]
    if not ok:
        error = record.get("error") or {}
        if isinstance(error, dict):
            bucket["last_error"] = redact_text(str(error.get("code") or error.get("message") or ""))


def _derived(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["cost_usd"] = round(float(out.get("cost_usd", 0.0)), 6)
    latency = out.pop("latency_ms", None)
    if isinstance(latency, dict):
        out["latency"] = _latency_summary(latency)
    return out


def _latency_summary(stats: dict[str, Any]) -> dict[str, float | int]:
    count = int(stats.get("count", 0) or 0)
    total = float(stats.get("sum", 0.0) or 0.0)
    samples = sorted(int(x) for x in (stats.get("samples") or []))
    return {
        "count": count,
        "avg_ms": round(total / count, 1) if count else 0.0,
        "p50_ms": _percentile(samples, 50),
        "p95_ms": _percentile(samples, 95),
    }


def _percentile(samples: list[int], pct: int) -> int:
    if not samples:
        return 0
    index = min(len(samples) - 1, max(0, round((pct / 100) * (len(samples) - 1))))
    return samples[index]


def _mean_latency(stats: dict[str, Any]) -> float | None:
    count = int(stats.get("count", 0) or 0)
    if not count:
        return None
    return float(stats.get("sum", 0.0) or 0.0) / count


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def day_key(when: float | None = None) -> str:
    """The UTC day a spend lands in (``YYYY-MM-DD``)."""
    return time.strftime("%Y-%m-%d", time.gmtime(when))
