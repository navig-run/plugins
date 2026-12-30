"""The gate, the modes and the journal — the part that must never be optimistic."""

from __future__ import annotations

import pytest

from navig_distribution import adapters, gates, lint, localize, policy, seed, service
from navig_distribution.store import DistributionStore


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


def _content(store: DistributionStore, *, channel_id: str | None = "newrpg",
             project_id: str = "schema", body: str | None = None) -> dict:
    return service.create_content({
        "project_id": project_id,
        "channel_id": channel_id,
        "title": "A persistent world on the map of your city",
        "blocks": [
            {"kind": "headline", "text": "A persistent world on the map of your city"},
            {"kind": "intro", "text": body or (
                "Schema is a persistent civic world laid over the map of real cities. "
                "Citizens join a Zone, accept a Mission and submit Proof for review.")},
            {"kind": "cta", "text": "https://schema.cx/?ref=newrpg"},
        ],
        "meta": {"canonical_url": "https://schema.cx/?ref=newrpg"},
    }, store)


def _prepare(store, content, channel_id="newrpg", identity="world-schema", **extra):
    return service.prepare_publication({
        "project_id": content["project_id"], "channel_id": channel_id,
        "content_id": content["id"], "identity_id": identity, **extra,
    }, store)


def test_a_clean_manual_publication_prepares_a_package_and_publishes_nothing(store, tmp_path):
    content = _content(store)
    prepared = _prepare(store, content)
    publication = prepared["publication"]
    assert publication["mode"] == policy.MANUAL

    result = service.publish(publication["id"], store=store, evidence_dir=tmp_path / "evidence")

    assert result["ok"] is True
    assert result["published"] is False
    assert "Manual publication" in result["manual_package"]
    assert result["evidence"].endswith(".md")
    stored = store.get_publication(publication["id"])
    assert stored["status"] != "PUBLISHED"
    assert stored["url"] is None


def test_preparing_the_same_act_twice_creates_one_publication(store):
    content = _content(store)
    first = _prepare(store, content)
    second = _prepare(store, content)
    assert first["publication"]["id"] == second["publication"]["id"]
    assert second["created"] is False
    assert len(store.list_publications("schema")) == 5  # 4 imported + 1 new


def test_editing_the_content_makes_it_a_different_act(store):
    content = _content(store)
    first = _prepare(store, content)
    edited = service.update_block(content["id"], content["blocks"][1]["id"],
                                  text="Schema is a civic world drawn over real cities.", store=store)
    second = _prepare(store, edited)
    assert second["publication"]["id"] != first["publication"]["id"]
    assert second["publication"]["idempotency_key"] != first["publication"]["idempotency_key"]


def test_a_stale_verification_blocks_the_publication(store):
    store.save_channel({**store.get_channel("newrpg"), "verified_at": "2024-01-01"})
    content = _content(store)
    prepared = _prepare(store, content)
    blockers = [b["check"] for b in prepared["gate"]["blockers"]]
    assert "policy" in blockers
    assert prepared["publication"]["status"] == "BLOCKED"


def test_an_ineligible_destination_blocks_the_publication(store):
    content = _content(store, channel_id="crazygames")
    prepared = _prepare(store, content, channel_id="crazygames")
    checks = [b["check"] for b in prepared["gate"]["blockers"]]
    assert "destination_eligibility" in checks


def test_approval_is_bound_to_the_content_hash_and_destination(store, tmp_path):
    channel = {**store.get_channel("newrpg"), "automation_policy": "allowed",
               "risk": "low", "verified_at": "2026-10-18"}
    store.save_channel(channel)
    service.recompute_project("schema", store)
    service.set_channel_mode("schema", "newrpg", mode=policy.APPROVAL, store=store)
    content = _content(store)
    prepared = _prepare(store, content)
    publication = prepared["publication"]
    assert publication["mode"] == policy.APPROVAL

    refused = service.publish(publication["id"], store=store, evidence_dir=tmp_path)
    assert refused["ok"] is False
    assert refused["error"] == "approval required"

    service.approve_publication(publication["id"], by="tests", store=store)
    edited = service.update_block(content["id"], content["blocks"][1]["id"],
                                 text="A different sentence entirely, which voids the approval.", store=store)
    assert edited["content_hash"] != publication["content_hash"]
    stale = service.publish(publication["id"], store=store, evidence_dir=tmp_path)
    assert stale["ok"] is False
    assert any("different content" in (b["detail"] or "") for b in stale["gate"]["blockers"])


def test_a_duplicate_publication_is_blocked_unless_it_is_an_update(store):
    content = _content(store)
    publication = _prepare(store, content)["publication"]
    store.save_publication({**publication, "status": "PUBLISHED",
                            "url": "https://newrpg.com/listing/schema"})

    # a NEW content version is a new act, so it reaches the gate and hits the duplicate check
    edited = service.update_block(content["id"], content["blocks"][1]["id"],
                                  text="A second, different description of the same world.", store=store)
    duplicate = service.prepare_publication({
        "project_id": "schema", "channel_id": "newrpg", "content_id": edited["id"],
        "identity_id": "world-schema",
    }, store)
    assert any(b["check"] == "duplicate" for b in duplicate["gate"]["blockers"])

    allowed = gates.evaluate(
        project=store.get_project("schema"), channel=store.get_channel("newrpg"),
        project_channel=store.get_project_channel("schema", "newrpg"),
        content=edited, identity=store.get_identity("world-schema"), approval=None,
        pub_policy=store.get_setting("publication_policy"),
        publications=store.list_publications("schema"), is_update=True)
    assert not any(b["check"] == "duplicate" for b in allowed.blockers)


def test_an_allowlisted_auto_destination_is_not_blocked_on_approval(store):
    # resolve_mode returns AUTO only for an allowlisted, automation-allowed, low-risk
    # channel; the gate then refused every AUTO anyway, so the allowlist did nothing.
    channel = {**store.get_channel("newrpg"), "automation_policy": "allowed",
               "risk": "low", "verified_at": "2026-10-18"}
    store.save_channel(channel)
    pub_policy = {**store.get_setting("publication_policy"), "autoAllowlist": ["newrpg"]}
    content = _content(store)
    report = gates.evaluate(
        project=store.get_project("schema"), channel=store.get_channel("newrpg"),
        project_channel=None, content=content,
        identity=store.get_identity("world-schema"), approval=None,
        pub_policy=pub_policy, publications=[],
    )
    assert report.mode == policy.AUTO
    assert not [b for b in report.blockers if b["check"] in ("approval", "mode")]
    assert any(c["check"] == "approval" and c["ok"] for c in report.checks)


def test_recording_a_publication_rejects_the_form_url(store, monkeypatch):
    content = _content(store)
    publication = _prepare(store, content)["publication"]
    with pytest.raises(ValueError):
        service.mark_published(publication["id"], url=str(publication["destination"]), store=store)

    monkeypatch.setattr(service, "verify_url", lambda url, **_: {"ok": True, "status": 200})
    result = service.mark_published(publication["id"], url="https://newrpg.com/games/schema", store=store)
    assert result["publication"]["status"] == "PUBLISHED"
    assert result["publication"]["last_verified"]


def test_a_failed_first_verification_is_retryable_not_needs_update(store, monkeypatch):
    # NEEDS_UPDATE is only reachable from PUBLISHED (the machine's table);
    # a first claim that fails verification never published anything, so the
    # honest state is RETRYABLE_ERROR — verify the fix that stopped the old
    # illegal DRAFTED/APPROVED → NEEDS_UPDATE write.
    content = _content(store)
    publication = _prepare(store, content)["publication"]
    monkeypatch.setattr(service, "verify_url", lambda url, **_: {"ok": False, "status": 404})
    result = service.mark_published(publication["id"], url="https://newrpg.com/games/gone", store=store)
    assert result["publication"]["status"] == "RETRYABLE_ERROR"


def test_a_destination_with_no_reviewed_adapter_refuses(store, tmp_path):
    channel = {**store.get_channel("newrpg"), "automation_policy": "allowed",
               "risk": "low", "verified_at": "2026-10-18"}
    store.save_channel(channel)
    service.recompute_project("schema", store)
    content = _content(store)
    publication = _prepare(store, content)["publication"]
    service.set_channel_mode("schema", "newrpg", mode=policy.APPROVAL, store=store)
    service.approve_publication(publication["id"], by="tests", store=store)

    result = service.publish(publication["id"], store=store, evidence_dir=tmp_path)
    assert result["ok"] is False
    assert "no reviewed adapter" in result["error"]
    assert store.get_publication(publication["id"])["status"] == "BLOCKED"


def test_an_identity_from_another_project_is_refused(store):
    content = _content(store)
    prepared = service.prepare_publication({
        "project_id": "schema", "channel_id": "newrpg", "content_id": content["id"],
        "identity_id": "navig-official",
    }, store)
    assert any(b["check"] == "identity" for b in prepared["gate"]["blockers"])


def test_the_gate_rejects_credentials_in_the_copy(store):
    content = _content(store, body="Contact me with sk-abcdefghijklmnop1234 before publishing.")
    prepared = _prepare(store, content)
    assert any(b["check"] == "secrets" for b in prepared["gate"]["blockers"])


def test_journal_readiness_and_concurrency_guard(store):
    content = _content(store)
    publication = _prepare(store, content)["publication"]
    assert store.find_publication_by_idem(publication["idempotency_key"]) is not None
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        store.save_publication({**publication, "id": "pub_other"})


# ── lint / canon / localize ────────────────────────────────────────────────

def test_the_linter_blocks_generated_text_tells():
    report = lint.lint_copy("This is a seamless, game-changing platform — a real revolution.")
    rules = {finding["rule"] for finding in report["errors"]}
    assert "em-dash" in rules
    assert "filler" in rules


def test_the_linter_blocks_fabricated_traction_and_testimonials():
    report = lint.lint_copy("Trusted by thousands of users. Users say it changed their life.")
    assert any(finding["rule"] == "fabrication" for finding in report["errors"])


def test_a_denial_of_a_property_is_allowed():
    assert lint.lint_copy("Schema is not decentralised and it is not open-source.")["ok"] is True


def test_canon_blocks_a_confusable_term_and_a_sealed_name():
    project = {"canon": {"confusable_pairs": [{"wrong": "Zone for a country", "right": "Cluster is the country"}],
                         "sealed_names": ["cloudflare"]}}
    report = lint.lint_copy("Zone for a country is how we scale. Hosted on Cloudflare.", project=project)
    rules = {finding["rule"] for finding in report["errors"]}
    assert "canon-vocabulary" in rules
    assert "canon-sealed" in rules


def test_french_glossary_rejects_a_forbidden_spelling():
    glossary = localize.load_glossary()
    result = localize.validate_locale("Notre le Soul est grand.", "fr", glossary)
    assert result["ok"] is False
    assert any(finding["rule"] == "forbidden-spelling" for finding in result["findings"])


def test_headline_limits_count_code_points():
    assert localize.check_limits("headline60", "x" * 60)["ok"] is True
    assert localize.check_limits("headline60", "x" * 61)["ok"] is False


# ── adapters ───────────────────────────────────────────────────────────────

def test_manual_package_is_redacted_and_never_claims_publication():
    package = adapters.build_manual_package(
        channel={"id": "newrpg"}, identity={"label": "Schema"},
        content={"title": "t", "meta": {"canonical_url": "https://schema.cx"}},
        body="body sk-abcdefghijklmnop1234", destination="https://newrpg.com/add-game")
    rendered = adapters.render_manual_package(package)
    assert "sk-abcd" not in rendered
    assert "[redacted]" in rendered
    assert "Nothing was submitted" in rendered


def test_form_matching_refuses_a_required_field_it_cannot_match():
    fields = [
        {"name": "title", "label": "Game title", "type": "text", "required": True},
        {"name": "mystery", "label": "Mystery", "type": "text", "required": True},
    ]
    match = adapters.match_fields(fields)
    assert "title" in match["matches"]
    plan = adapters.plan_fill(match, {"title": "Schema"})
    assert plan["blockers"], "an unmatched required field must be a refusal"


def test_cdp_refuses_a_destination_that_never_permitted_automation():
    with pytest.raises(adapters.CdpSafetyError):
        adapters.assert_cdp_safety(
            mode="approval", channel={"automation_policy": "unknown", "status": "VERIFIED"},
            destination="https://newrpg.com/add-game", approved_destination=None, debug_port=None)



def test_the_manual_package_sends_the_operator_to_the_submission_form(store, tmp_path):
    """A canonical_url is the PROMOTED link, not where the form lives (PR #2008 review)."""
    content = _content(store)
    publication = _prepare(store, content)["publication"]
    assert "schema.cx" in publication["destination"]  # the stored promoted link

    result = service.publish(publication["id"], store=store, evidence_dir=tmp_path / "evidence")

    package = result["manual_package"]
    assert "**Destination:** https://newrpg.com/add-game" in package
    assert "Open https://newrpg.com/add-game in your own browser" in package
    assert f"**Link:** {publication['destination']}" in package


def test_an_approval_after_the_scheduled_time_is_still_queued(store):
    store.save_channel({**store.get_channel("newrpg"), "automation_policy": "allowed",
                        "risk": "low", "verified_at": "2026-10-18"})
    service.recompute_project("schema", store)
    service.set_channel_mode("schema", "newrpg", mode=policy.APPROVAL, store=store)
    content = _content(store)
    publication = _prepare(store, content, scheduled_for="2020-01-01T00:00:00Z")["publication"]

    service.approve_publication(publication["id"], by="tests", store=store)

    assert store.get_publication(publication["id"])["status"] == "SCHEDULED"
    due = service.publish_due(store=store, dry_run=True)
    assert [row["id"] for row in due["results"]] == [publication["id"]]
