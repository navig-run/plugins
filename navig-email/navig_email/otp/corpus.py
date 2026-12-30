"""Phase 0: the corpus and the scoring harness that decides whether to build on regex.

The gate, from the design: Layer 1+2 must reach **≥ 95% precision, ≥ 80% recall**, and
**> 99% specificity on negatives** before any fill automation is trusted. This module is
how that number is produced instead of asserted.

Layout, under the space (``mailroom/otp/corpus/``):

* ``raw/<id>.json``           — the shaped message the extractor sees (contains the body;
                                local-only mail data, never leaves the machine)
* ``labels.jsonl``            — one row per message: auth/not, SHA-256 of each code
                                (never the code itself), sender, language
* ``manifest.json``           — what was harvested, from which account, when

Everything here is deterministic and offline: harvest writes files, score reads them.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from navig_sdk.files import atomic_write_json, load_json_safe

from .. import messages as M
from . import extractor

SCHEMA_VERSION = 1

#: Positive harvest queries (Gmail syntax). Subject first — most senders put the code there.
POSITIVE_QUERIES: tuple[str, ...] = (
    'subject:"verification code"',
    'subject:"security code"',
    'subject:"one-time"',
    'subject:"confirm your email"',
    'subject:"magic link"',
    'subject:"sign in"',
    'subject:"reset your password"',
    'subject:"verify your identity"',
    'subject:"2FA"',
    'subject:"code de vérification"',
    'subject:"Bestätigungscode"',
    'subject:"código de verificación"',
    'subject:"код подтверждения"',
    'body:"verification code"',
    'body:"one-time passcode"',
    'body:"code de vérification"',
    'body:"one-time password"',
)

#: Negative harvest queries — the false-positive fuel the harness measures specificity on.
NEGATIVE_QUERIES: tuple[str, ...] = (
    'subject:"order"',
    'subject:"invoice"',
    'subject:"receipt"',
    'subject:"tracking"',
    'subject:"statement"',
    'subject:"promo"',
    'subject:"newsletter"',
)


@dataclass
class Metrics:
    """Counts behind precision/recall/specificity, at one aggregation level."""

    true_positive: int = 0
    false_positive: int = 0  # autofilled a negative, or autofilled the wrong code
    false_negative: int = 0  # an auth mail it did not autofill correctly
    true_negative: int = 0
    positives: int = 0
    negatives: int = 0

    @property
    def precision(self) -> float:
        decided = self.true_positive + self.false_positive
        return self.true_positive / decided if decided else 0.0

    @property
    def recall(self) -> float:
        return self.true_positive / self.positives if self.positives else 0.0

    @property
    def specificity(self) -> float:
        return self.true_negative / self.negatives if self.negatives else 0.0

    def add(self, other: "Metrics") -> None:
        self.true_positive += other.true_positive
        self.false_positive += other.false_positive
        self.false_negative += other.false_negative
        self.true_negative += other.true_negative
        self.positives += other.positives
        self.negatives += other.negatives

    def to_public(self) -> dict[str, Any]:
        return {
            "tp": self.true_positive,
            "fp": self.false_positive,
            "fn": self.false_negative,
            "tn": self.true_negative,
            "positives": self.positives,
            "negatives": self.negatives,
            "precision": round(self.precision, 4),
            "recall": round(self.recall, 4),
            "specificity": round(self.specificity, 4),
        }


@dataclass
class ScoreReport:
    """The harness verdict: overall metrics, per-sender detail, and the gate."""

    overall: Metrics = field(default_factory=Metrics)
    by_sender: dict[str, Metrics] = field(default_factory=dict)
    misses: list[dict[str, Any]] = field(default_factory=list)
    unlabeled: int = 0
    thresholds: dict[str, float] = field(default_factory=dict)
    passed: bool = False
    reasons: list[str] = field(default_factory=list)

    def to_public(self) -> dict[str, Any]:
        return {
            "overall": self.overall.to_public(),
            "by_sender": {k: v.to_public() for k, v in sorted(self.by_sender.items())},
            "misses": self.misses[:20],
            "unlabeled": self.unlabeled,
            "thresholds": self.thresholds,
            "passed": self.passed,
            "reasons": self.reasons,
        }


def hash_code(value: str) -> str:
    return hashlib.sha256(str(value or "").strip().encode("utf-8")).hexdigest()


def _safe_id(message_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(message_id))[:120] or "unknown"


# ── harvest ────────────────────────────────────────────────────────────────


async def harvest(
    connector: Any,
    corpus_dir: Path,
    *,
    account: str = "",
    window: str = "2y",
    limit: int = 60,
    include_negatives: bool = True,
) -> dict[str, Any]:
    """Fetch the query set, shape it, and store every unseen message under ``raw/``."""
    raw_dir = corpus_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    queries = POSITIVE_QUERIES + (NEGATIVE_QUERIES if include_negatives else ())
    seen: set[str] = set()
    fetched = 0
    for query in queries:
        try:
            entries = await connector.iter_message_ids(
                f"{query} newer_than:{window}", limit=limit, include_spam_trash=True
            )
        except Exception:  # noqa: BLE001 — one unsupported query must not kill the harvest
            continue
        ids = [str(e.get("id") or "") for e in entries if e.get("id")]
        ids = [i for i in ids if i and i not in seen]
        if not ids:
            continue
        seen.update(ids)
        try:
            raw = await connector.get_many(ids, format="full")
        except Exception:  # noqa: BLE001
            continue
        for message in raw:
            full = dict(message)
            body = connector._extract_body(full.get("payload") or {})  # noqa: SLF001
            shaped = M.shape(full, body=body)
            target = raw_dir / f"{_safe_id(shaped['id'])}.json"
            if target.exists():
                continue
            atomic_write_json(
                {
                    "id": shaped["id"],
                    "from": shaped["from"],
                    "to": shaped["to"],
                    "subject": shaped["subject"],
                    "date": shaped["date"],
                    "body": shaped["body"],
                    "snippet": shaped["snippet"],
                    "headers": shaped["headers"],
                    "labels": shaped["labels"],
                    "query": query,
                },
                target,
            )
            fetched += 1
    manifest = load_json_safe(corpus_dir / "manifest.json", default={}) or {}
    stats = {
        "schema": SCHEMA_VERSION,
        "account": account,
        "harvested_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "window": window,
        "queries": list(queries),
        "new_messages": fetched,
        "total_messages": len(list(raw_dir.glob("*.json"))),
        "previous": int(manifest.get("total_messages") or 0),
    }
    atomic_write_json(stats, corpus_dir / "manifest.json")
    return stats


# ── labels ─────────────────────────────────────────────────────────────────


def load_labels(corpus_dir: Path) -> dict[str, dict[str, Any]]:
    """Message id → label row (later rows win, so a relabel is just another row)."""
    path = corpus_dir / "labels.jsonl"
    out: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("id"):
            out[str(row["id"])] = row
    return out


def label(
    corpus_dir: Path,
    message_id: str,
    *,
    is_auth: bool,
    codes: Iterable[str] = (),
    language: str = "",
) -> dict[str, Any]:
    """Record ground truth for one message. Codes are hashed, never stored."""
    row = {
        "id": str(message_id),
        "is_auth": bool(is_auth),
        "codes": [hash_code(c) for c in codes if str(c).strip()],
        "language": language,
        "labeled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    path = corpus_dir / "labels.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def load_raw(corpus_dir: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for path in sorted((corpus_dir / "raw").glob("*.json")):
        data = load_json_safe(path, default={})
        if isinstance(data, dict) and data.get("id"):
            out[str(data["id"])] = data
    return out


# ── scoring ────────────────────────────────────────────────────────────────


def score(
    corpus_dir: Path,
    *,
    templates: Any = None,
    precision_at: float = 0.95,
    recall_at: float = 0.80,
    specificity_at: float = 0.99,
) -> ScoreReport:
    """Run the extractor over the labeled corpus and compare it with ground truth."""
    labels = load_labels(corpus_dir)
    raw = load_raw(corpus_dir)
    report = ScoreReport(
        thresholds={"precision": precision_at, "recall": recall_at, "specificity": specificity_at}
    )
    if not raw:
        report.reasons.append("the corpus is empty — run `corpus harvest` first")
        return report

    by_sender: dict[str, Metrics] = {}
    for message_id, message in raw.items():
        truth = labels.get(message_id)
        if truth is None:
            report.unlabeled += 1
            continue
        extraction = extractor.extract(message, templates=templates)
        sender = extractor.best_sender_domain(message) or "unknown"
        bucket = by_sender.setdefault(sender, Metrics())
        decision = extraction.decision
        if truth.get("is_auth"):
            wanted = set(truth.get("codes") or [])
            got = hash_code(extraction.value) if extraction.value else ""
            bucket.positives += 1
            if decision == "autofill" and got in wanted:
                bucket.true_positive += 1
            else:
                bucket.false_negative += 1
                if decision == "autofill":
                    bucket.false_positive += 1  # autofilled the wrong token: dangerous
                report.misses.append(
                    {
                        "id": message_id,
                        "sender": sender,
                        "subject": str(message.get("subject") or "")[:70],
                        "decision": decision,
                        "reason": extraction.reason,
                    }
                )
        else:
            bucket.negatives += 1
            if decision == "autofill":
                bucket.false_positive += 1
                report.misses.append(
                    {
                        "id": message_id,
                        "sender": sender,
                        "subject": str(message.get("subject") or "")[:70],
                        "decision": decision,
                        "reason": "false positive on a negative message",
                    }
                )
            else:
                bucket.true_negative += 1
    report.by_sender = by_sender
    for bucket in by_sender.values():
        report.overall.add(bucket)

    if report.overall.positives < 30:
        report.reasons.append(f"only {report.overall.positives} positive messages — the bar needs 30+")
    if report.overall.negatives < 30:
        report.reasons.append(f"only {report.overall.negatives} negative messages — the bar needs 30+")
    if report.overall.precision < precision_at:
        report.reasons.append(f"precision {report.overall.precision:.2%} is below {precision_at:.0%}")
    if report.overall.recall < recall_at:
        report.reasons.append(f"recall {report.overall.recall:.2%} is below {recall_at:.0%}")
    if report.overall.specificity < specificity_at:
        report.reasons.append(
            f"specificity {report.overall.specificity:.2%} is below {specificity_at:.0%}"
        )
    report.passed = not report.reasons
    return report


def pending(corpus_dir: Path) -> list[dict[str, Any]]:
    """Harvested messages still waiting for a label, with the extractor's view for review."""
    labels = load_labels(corpus_dir)
    out: list[dict[str, Any]] = []
    for message_id, message in load_raw(corpus_dir).items():
        if message_id in labels:
            continue
        extraction = extractor.extract(message)
        top = extraction.top
        out.append(
            {
                "id": message_id,
                "sender": extractor.best_sender_domain(message),
                "subject": str(message.get("subject") or "")[:80],
                "decision": extraction.decision,
                "masked": top.masked if top is not None else "",
            }
        )
    return out


def corpus_stats(corpus_dir: Path) -> dict[str, Any]:
    manifest = load_json_safe(corpus_dir / "manifest.json", default={}) or {}
    raw = load_raw(corpus_dir)
    labels = load_labels(corpus_dir)
    positives = sum(1 for row in labels.values() if row.get("is_auth"))
    return {
        "messages": len(raw),
        "labeled": len(labels),
        "unlabeled": max(0, len(raw) - len(labels)),
        "positives": positives,
        "negatives": len(labels) - positives,
        "account": manifest.get("account", ""),
        "harvested_at": manifest.get("harvested_at", ""),
        "dir": str(corpus_dir),
    }
