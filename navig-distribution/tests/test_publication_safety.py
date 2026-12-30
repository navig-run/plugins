"""Publication safety — the completion-pass fixes, pinned as regressions.

Covers: never re-post an already-submitted row (double-post), verify-before-
retry after an uncertain result, honest SUBMITTED/RETRYABLE_ERROR states with
honest analytics events, legal-only state-machine writes (including the manual
package and restored-URL edges), BLOCKED re-entry through approval, transport
error redaction, and the CLI passing the NAVIG Social transport.
"""

from __future__ import annotations

import pytest

from navig_distribution import policy, seed, service, states
from navig_distribution.store import DistributionStore


def _content(store: DistributionStore, *, channel_id: str = "devto-community",
             project_id: str = "schema") -> dict:
    return service.create_content({
        "project_id": project_id,
        "channel_id": channel_id,
        "title": "A persistent world on the map of your city",
        "blocks": [
            {"kind": "headline", "text": "A persistent world on the map of your city"},
            {"kind": "intro", "text": (
                "Schema is a persistent civic world laid over the map of real cities. "
                "Citizens join a Zone, accept a Mission and submit Proof for review.")},
            {"kind": "cta", "text": "https://schema.cx/?ref=distribution-test"},
        ],
        "meta": {"canonical_url": "https://schema.cx/?ref=distribution-test"},
    }, store)


def _prepare_approved(store, channel_id="devto-community"):
    # Seed ships automation_policy unset everywhere (fresh policy: everything
    # manual). The publication tests open a real approval-mode transport the
    # same way test_publication does: state automation is acceptable, then
    # recompute the project's eligibility (test_publication.py:162-166).
    channel = {**store.get_channel(channel_id), "automation_policy": "allowed",
               "risk": "low", "verified_at": "2026-10-18"}
    store.save_channel(channel)
    service.recompute_project("schema", store)
    content = _content(store, channel_id=channel_id)
    prepared = service.prepare_publication({
        "project_id": content["project_id"], "channel_id": channel_id,
        "content_id": content["id"], "identity_id": "world-schema",
    }, store)
    publication = prepared["publication"]
    if publication["status"] == "NEEDS_APPROVAL":
        publication = service.approve_publication(
            publication["id"], by="tests", store=store)["publication"]
    return publication


def _fresh_store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


def _no_mirror(monkeypatch):
    calls: list[dict] = []
    import navig_distribution.social_bridge as bridge

    monkeypatch.setattr(bridge, "mirror_receipt", lambda pub, result: calls.append(result))
    return calls


def test_social_success_records_published_and_counts_the_event(tmp_path, monkeypatch):
    store = _fresh_store(tmp_path)
    _no_mirror(monkeypatch)
    pub = _prepare_approved(store)
    assert pub["status"] == "APPROVED"

    result = service.publish(
        pub["id"], store=store,
        social_publish=lambda **kw: {"ok": True, "url": "https://www.reddit.com/r/montpellier/xyz"},
    )

    final = store.get_publication(pub["id"])
    assert result["ok"] is True and result["published"] is True
    assert final["status"] == "PUBLISHED"
    assert final["url"].endswith("/xyz")
    summary = store.analytics_summary("schema")
    assert summary.get("published", {}).get("count") == 1
    assert "publish_failed" not in summary


def test_social_accepted_without_url_is_submitted_not_published(tmp_path, monkeypatch):
    store = _fresh_store(tmp_path)
    _no_mirror(monkeypatch)
    pub = _prepare_approved(store)

    result = service.publish(
        pub["id"], store=store,
        social_publish=lambda **kw: {"ok": True, "url": None},
    )

    final = store.get_publication(pub["id"])
    assert result["ok"] is True
    assert result["published"] is False
    assert final["status"] == "SUBMITTED"
    assert final.get("url") is None
    summary = store.analytics_summary("schema")
    assert "published" not in summary
    assert summary.get("publish_submitted", {}).get("count") == 1


def test_social_failure_is_retryable_and_never_counts_published(tmp_path, monkeypatch):
    store = _fresh_store(tmp_path)
    _no_mirror(monkeypatch)
    pub = _prepare_approved(store)

    result = service.publish(
        pub["id"], store=store,
        social_publish=lambda **kw: {"ok": False, "error": "platform returned 500"},
    )

    final = store.get_publication(pub["id"])
    assert result["ok"] is False
    assert final["status"] == "RETRYABLE_ERROR"
    assert states.bucket(final["status"]) == "dead"
    summary = store.analytics_summary("schema")
    assert summary.get("publish_failed", {}).get("count") == 1
    assert "published" not in summary


def test_an_identity_refusal_is_blocked_not_retryable(tmp_path, monkeypatch):
    # A retry cannot change which account a single-account network posts as.
    store = _fresh_store(tmp_path)
    _no_mirror(monkeypatch)
    pub = _prepare_approved(store)

    result = service.publish(
        pub["id"], store=store,
        social_publish=lambda **kw: {"ok": False, "blocked": True,
                                     "error": "reddit publishes only as its default account"},
    )

    final = store.get_publication(pub["id"])
    assert result["ok"] is False
    assert final["status"] == "BLOCKED"
    assert "default account" in (final.get("notes") or "")
    assert "published" not in store.analytics_summary("schema")


def test_a_published_row_is_never_posted_twice(tmp_path, monkeypatch):
    store = _fresh_store(tmp_path)
    _no_mirror(monkeypatch)
    pub = _prepare_approved(store)
    calls = []

    def fake(**kw):
        calls.append(kw)
        return {"ok": True, "url": "https://www.reddit.com/r/montpellier/once"}

    service.publish(pub["id"], store=store, social_publish=fake)
    assert len(calls) == 1

    second = service.publish(pub["id"], store=store, social_publish=fake)
    # Already-published is the desired state (ok), but the row must never
    # reach the transport again — the duplicate submission is refused.
    assert second["ok"] is True and second["published"] is True
    assert "already PUBLISHED" in second["error"]
    assert len(calls) == 1, "a published row must never reach the transport again"


def test_retry_after_uncertain_result_requires_the_flag(tmp_path, monkeypatch):
    store = _fresh_store(tmp_path)
    _no_mirror(monkeypatch)
    pub = _prepare_approved(store)
    calls = []

    def failing(**kw):
        calls.append(kw)
        return {"ok": False, "error": "timeout waiting for the platform"}

    service.publish(pub["id"], store=store, social_publish=failing)
    assert store.get_publication(pub["id"])["status"] == "RETRYABLE_ERROR"
    assert len(calls) == 1

    refused = service.publish(pub["id"], store=store, social_publish=failing)
    assert refused["ok"] is False
    assert "uncertain" in refused["error"]
    assert len(calls) == 1, "an uncertain result must be verified before any retry"

    retried = service.publish(pub["id"], store=store, social_publish=failing, retry=True)
    assert retried["ok"] is False  # still failing, but it was allowed to try
    assert len(calls) == 2


def test_retry_with_a_live_url_verifies_instead_of_reposting(tmp_path, monkeypatch):
    store = _fresh_store(tmp_path)
    _no_mirror(monkeypatch)
    pub = _prepare_approved(store)
    calls = []

    def uncertain(**kw):
        calls.append(kw)
        return {"ok": False, "error": "response lost after submit",
                "url": "https://www.reddit.com/r/montpellier/lost-response"}

    # The transport failed but a URL reached the receipt — post it as RETRYABLE.
    service.publish(pub["id"], store=store, social_publish=lambda **kw: {
        "ok": True, "url": "https://www.reddit.com/r/montpellier/maybe",
    })
    # Simulate the uncertain outcome: URL recorded, status not confirmed live.
    store.save_publication({**store.get_publication(pub["id"]),
                            "status": "RETRYABLE_ERROR"})

    monkeypatch.setattr(service, "verify_url",
                        lambda url, **_: {"ok": True, "status": 200})
    checked = service.publish(pub["id"], store=store, social_publish=uncertain)

    assert checked.get("already_live") is True
    assert checked["published"] is True
    assert store.get_publication(pub["id"])["status"] == "PUBLISHED"
    assert len(calls) == 0, "verification must win over re-posting"


def test_record_then_verify_walk_legal_states(tmp_path, monkeypatch):
    store = _fresh_store(tmp_path)
    content = _content(store, channel_id="newrpg")
    prepared = service.prepare_publication({
        "project_id": "schema", "channel_id": "newrpg",
        "content_id": content["id"], "identity_id": "world-schema",
    }, store)
    pub = prepared["publication"]
    assert pub["mode"] == policy.MANUAL

    # First claim fails verification → honest RETRYABLE_ERROR, not NEEDS_UPDATE.
    monkeypatch.setattr(service, "verify_url", lambda url, **_: {"ok": False, "status": 404})
    service.mark_published(pub["id"], url="https://newrpg.com/games/gone", store=store)
    assert store.get_publication(pub["id"])["status"] == "RETRYABLE_ERROR"

    # Page comes back → verify promotes to PUBLISHED through legal hops.
    monkeypatch.setattr(service, "verify_url", lambda url, **_: {"ok": True, "status": 200})
    service.verify_publication(pub["id"], store=store)
    assert store.get_publication(pub["id"])["status"] == "PUBLISHED"

    # Page disappears while PUBLISHED → NEEDS_UPDATE (the only legal entry).
    monkeypatch.setattr(service, "verify_url", lambda url, **_: {"ok": False, "status": 404})
    service.verify_publication(pub["id"], store=store)
    assert store.get_publication(pub["id"])["status"] == "NEEDS_UPDATE"

    # Page returns, content unchanged → restored without a fake re-approval.
    monkeypatch.setattr(service, "verify_url", lambda url, **_: {"ok": True, "status": 200})
    service.verify_publication(pub["id"], store=store)
    assert store.get_publication(pub["id"])["status"] == "PUBLISHED"


def test_a_blocked_row_reenters_through_approval_when_the_gate_passes(tmp_path):
    store = _fresh_store(tmp_path)
    channel = {**store.get_channel("newrpg"), "verified_at": "2026-01-01"}
    store.save_channel(channel)
    content = _content(store, channel_id="newrpg")
    prepared = service.prepare_publication({
        "project_id": "schema", "channel_id": "newrpg",
        "content_id": content["id"], "identity_id": "world-schema",
    }, store)
    assert prepared["publication"]["status"] == "BLOCKED"

    # Verification is current again: the gate passes and the row re-enters
    # as NEEDS_APPROVAL (BLOCKED → APPROVED directly is illegal by design).
    store.save_channel({**store.get_channel("newrpg"), "verified_at": "2026-10-18"})
    republished = service.publish(prepared["publication"]["id"], store=store)
    assert republished["ok"] is False
    assert "re-approve" in republished["error"]
    assert store.get_publication(prepared["publication"]["id"])["status"] == "NEEDS_APPROVAL"

    service.approve_publication(prepared["publication"]["id"], by="tests", store=store)
    assert store.get_publication(prepared["publication"]["id"])["status"] == "APPROVED"


def test_transport_errors_are_redacted_before_they_are_stored(tmp_path, monkeypatch):
    store = _fresh_store(tmp_path)
    _no_mirror(monkeypatch)
    pub = _prepare_approved(store)

    service.publish(
        pub["id"], store=store,
        social_publish=lambda **kw: {
            "ok": False,
            "error": "auth failed: token=sk-abcdefghijklmnop123456 rejected",
        },
    )

    final = store.get_publication(pub["id"])
    stored = str((final.get("receipt") or {}).get("error") or "")
    assert "sk-abcdefghijklmnop123456" not in stored, "transport errors must be redacted"
    attempts = store.list_attempts(pub["id"])
    assert attempts, "the failed attempt must be recorded"
    assert all("sk-abcdefghijklmnop123456" not in str(a.get("detail") or "")
               for a in attempts)


def test_state_machine_edges_the_fixes_rely_on():
    # The manual-package submission edge.
    assert states.can_transition("DRAFTED", "SUBMITTING")
    # The restored-URL edge (content_hash is the approval's binding, unchanged).
    assert states.can_transition("NEEDS_UPDATE", "PUBLISHED")
    # Publishing still never jumps APPROVED straight to PUBLISHED.
    with pytest.raises(states.TransitionError):
        states.assert_transition("APPROVED", "PUBLISHED")
    # NEEDS_UPDATE stays unreachable from the not-yet-live states.
    assert not states.can_transition("DRAFTED", "NEEDS_UPDATE")
    assert not states.can_transition("SUBMITTED", "NEEDS_UPDATE")


def test_cli_publish_run_passes_the_social_transport(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from navig_distribution.commands import distribution as commands_mod

    seen: dict = {}

    def recorder(publication_id, *, store=None, social_publish=None, retry=False, **kw):
        seen.update({"id": publication_id, "social": social_publish, "retry": retry})
        return {"ok": False, "published": False, "error": "recorded"}

    monkeypatch.setattr(commands_mod, "publish", recorder)
    runner = CliRunner()
    result = runner.invoke(commands_mod.distribution_app, ["publish", "run", "pub_test"])
    assert result.exit_code == 0, result.output
    assert seen["social"] is not None, "the CLI must pass the NAVIG Social transport (D1)"

    seen.clear()
    result = runner.invoke(commands_mod.distribution_app,
                           ["publish", "run", "pub_test", "--retry"])
    assert result.exit_code == 0, result.output
    assert seen["retry"] is True
