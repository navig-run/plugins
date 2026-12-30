"""Phase 0 harness: harvest writes the corpus, labels are hashes, score tells the truth.

The point of these tests is the arithmetic: a true positive is an autofill of the
*labeled* code, an autofill on a negative is a false positive, and the gate is not
"passed" until there are enough messages to mean anything.
"""

from __future__ import annotations

import json

import pytest

from navig_email.otp import corpus
from navig_email.otp.fingerprints import TemplateStore


def write_raw(corpus_dir, message: dict) -> None:
    raw_dir = corpus_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / f"{message['id']}.json").write_text(json.dumps(message), encoding="utf-8")


def auth_mail(message_id: str, subject: str, body: str, sender: str) -> dict:
    return {
        "id": message_id,
        "from": sender,
        "to": "me@cybesis.com",
        "subject": subject,
        "body": body,
        "snippet": body[:80],
        "headers": {},
        "labels": ["INBOX"],
        "date": "2026-10-21T09:00:00+00:00",
    }


def build_corpus(corpus_dir) -> None:
    write_raw(corpus_dir, auth_mail(
        "p1", "112312 is your verification code", "112312 is your code.", "no-reply@higgsfield.ai"))
    write_raw(corpus_dir, auth_mail(
        "p2", "Code de vérification", "Votre code de vérification est :\n\n483920", "no-reply@o2switch.fr"))
    write_raw(corpus_dir, auth_mail(
        "p3", "Код подтверждения 553311", "Никому не сообщайте.", "noreply@yandex.ru"))
    write_raw(corpus_dir, auth_mail(
        "n1", "Your order has shipped", "Order #12345678 total 89.99 EUR.", "orders@shop.example"))
    write_raw(corpus_dir, auth_mail(
        "n2", "Save 20% this week", "Use promo code SAVE20 at checkout.", "news@shop.example"))
    write_raw(corpus_dir, auth_mail(
        "n3", "Your 2024 statement", "Your annual statement is ready.", "bank@example"))
    corpus.label(corpus_dir, "p1", is_auth=True, codes=["112312"])
    corpus.label(corpus_dir, "p2", is_auth=True, codes=["483920"])
    corpus.label(corpus_dir, "p3", is_auth=True, codes=["553311"])
    corpus.label(corpus_dir, "n1", is_auth=False)
    corpus.label(corpus_dir, "n2", is_auth=False)
    corpus.label(corpus_dir, "n3", is_auth=False)


def test_labels_store_hashes_never_codes(tmp_path) -> None:
    corpus.label(tmp_path, "x1", is_auth=True, codes=["483920"])
    stored = (tmp_path / "labels.jsonl").read_text(encoding="utf-8")
    assert "483920" not in stored
    assert corpus.hash_code("483920") in stored


def test_score_counts_true_positives_and_specificity(tmp_path) -> None:
    build_corpus(tmp_path)
    report = corpus.score(tmp_path, templates=TemplateStore.with_seeds())
    assert report.overall.positives == 3
    assert report.overall.negatives == 3
    assert report.overall.true_positive == 3
    assert report.overall.false_positive == 0
    assert report.overall.true_negative == 3
    assert report.overall.precision == 1.0
    assert report.overall.recall == 1.0
    assert report.overall.specificity == 1.0


def test_the_gate_needs_enough_messages(tmp_path) -> None:
    build_corpus(tmp_path)
    report = corpus.score(tmp_path, templates=TemplateStore.with_seeds())
    assert report.passed is False
    assert any("positive messages" in reason for reason in report.reasons)


def test_a_wrong_labeled_code_is_a_miss_not_a_hit(tmp_path) -> None:
    build_corpus(tmp_path)
    corpus.label(tmp_path, "p1", is_auth=True, codes=["999999"])  # relabel with a different code
    report = corpus.score(tmp_path, templates=TemplateStore.with_seeds())
    assert report.overall.true_positive == 2
    assert report.overall.false_negative == 1
    assert report.overall.false_positive == 1  # autofilled a code the label says is wrong
    assert report.overall.precision < 1.0
    assert report.passed is False


def test_unlabeled_messages_are_reported_not_guessed(tmp_path) -> None:
    build_corpus(tmp_path)
    write_raw(tmp_path, auth_mail("u1", "Verification code 111222", "111222", "noreply@x.example"))
    report = corpus.score(tmp_path, templates=TemplateStore.with_seeds())
    assert report.unlabeled == 1


def test_pending_lists_unlabeled_with_masked_candidates(tmp_path) -> None:
    write_raw(tmp_path, auth_mail("u1", "Verification code", "Your code is 881122.", "a@b.example"))
    rows = corpus.pending(tmp_path)
    assert len(rows) == 1
    assert rows[0]["masked"].endswith("1122")
    assert "881122" not in str(rows)


def test_corpus_stats_counts_sides(tmp_path) -> None:
    build_corpus(tmp_path)
    stats = corpus.corpus_stats(tmp_path)
    assert stats["messages"] == 6
    assert stats["labeled"] == 6
    assert stats["positives"] == 3
    assert stats["negatives"] == 3


class _FakeConnector:
    """The two methods harvest needs, backed by in-memory Gmail-shaped mail."""

    def __init__(self, messages: list[dict]) -> None:
        self.messages = messages

    async def iter_message_ids(self, query: str, *, limit=None, include_spam_trash=False):
        if "order" in query or "invoice" in query:
            return []
        return [{"id": m["id"]} for m in self.messages]

    async def get_many(self, ids, *, format="metadata"):
        return [m for m in self.messages if m["id"] in ids]

    def _extract_body(self, payload):  # noqa: ANN001, ANN201
        return payload.get("_body", "")


def raw_message(message_id: str, subject: str, body: str, sender: str) -> dict:
    return {
        "id": message_id,
        "threadId": message_id,
        "payload": {"headers": [
            {"name": "From", "value": sender},
            {"name": "To", "value": "me@cybesis.com"},
            {"name": "Subject", "value": subject},
        ], "_body": body},
        "snippet": body[:60],
        "internalDate": "1792480000000",
        "labelIds": ["INBOX"],
    }


@pytest.mark.asyncio
async def test_harvest_stores_unseen_messages_and_a_manifest(tmp_path) -> None:
    connector = _FakeConnector([
        raw_message("m1", "112312 is your verification code", "112312", "noreply@higgsfield.ai"),
        raw_message("m2", "Code de vérification", "Votre code est 483920", "no-reply@o2switch.fr"),
    ])
    stats = await corpus.harvest(connector, tmp_path, account="me@gmail.com", window="1y", limit=10)
    assert stats["new_messages"] == 2
    assert stats["total_messages"] == 2
    assert (tmp_path / "manifest.json").exists()
    stored = corpus.load_raw(tmp_path)
    assert set(stored) == {"m1", "m2"}
    assert stored["m1"]["subject"].startswith("112312")


@pytest.mark.asyncio
async def test_harvest_is_idempotent(tmp_path) -> None:
    connector = _FakeConnector([raw_message("m1", "Verification code", "112312", "a@b.example")])
    await corpus.harvest(connector, tmp_path, account="me@gmail.com")
    second = await corpus.harvest(connector, tmp_path, account="me@gmail.com")
    assert second["new_messages"] == 0
    assert second["total_messages"] == 1
