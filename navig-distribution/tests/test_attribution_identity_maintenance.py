"""Attribution, identity binding and maintenance — the completion-pass fixes."""

from __future__ import annotations

from types import SimpleNamespace

from navig_distribution import seed, service, social_bridge
from navig_distribution.store import DistributionStore


def _store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


def test_prepare_attaches_a_channel_ref_when_the_content_has_none(tmp_path):
    store = _store(tmp_path)
    content = service.create_content({
        "project_id": "schema",
        "channel_id": "devto-community",
        "title": "A landing page with no ref",
        "blocks": [{"kind": "headline", "text": "A landing page with no ref"}],
        "meta": {"canonical_url": "https://schema.cx/landing"},
    }, store)
    prepared = service.prepare_publication({
        "project_id": "schema", "channel_id": "devto-community",
        "content_id": content["id"], "identity_id": "world-schema",
    }, store)
    destination = prepared["publication"]["destination"]
    assert "ref=devto-community" in destination, (
        "the posted destination must carry the channel slug as its joinable ref"
    )
    assert "utm_source=distribution" in destination

    # Deterministic: re-preparing finds the same row (the tracked URL is stable).
    again = service.prepare_publication({
        "project_id": "schema", "channel_id": "devto-community",
        "content_id": content["id"], "identity_id": "world-schema",
    }, store)
    assert again["created"] is False
    assert again["publication"]["destination"] == destination


def test_an_author_ref_is_left_alone(tmp_path):
    store = _store(tmp_path)
    content = service.create_content({
        "project_id": "schema",
        "channel_id": "devto-community",
        "title": "Already attributed",
        "blocks": [{"kind": "headline", "text": "Already attributed"}],
        "meta": {"canonical_url": "https://schema.cx/?ref=author-chosen"},
    }, store)
    prepared = service.prepare_publication({
        "project_id": "schema", "channel_id": "devto-community",
        "content_id": content["id"], "identity_id": "world-schema",
    }, store)
    assert prepared["publication"]["destination"] == "https://schema.cx/?ref=author-chosen"


def test_a_visit_event_with_only_a_ref_resolves_its_channel(tmp_path):
    store = _store(tmp_path)
    resolved = service.record_event(
        {"project_id": "schema", "kind": "visit", "ref": "devto-community",
         "url": "https://dev.to/", "source": "landing"}, store)
    assert resolved["channel_id"] == "devto-community"

    unknown = service.record_event(
        {"project_id": "schema", "kind": "visit", "ref": "not-a-channel"}, store)
    assert unknown["channel_id"] is None
    assert unknown["ref"] == "not-a-channel"


def test_maintenance_reports_expiry_and_runs_the_real_pass(tmp_path):
    store = _store(tmp_path)
    # The real pass must import and call core's expire_due (this used to have
    # no production caller at all) — it returns an int on an empty store.
    assert isinstance(service._expire_due_posts(), int)

    data = service.maintenance(store)
    assert data["expired_scheduled_posts"] >= 0
    assert isinstance(data["stale_channels"], list)
    assert "policy" in data and "recomputed_pairs" in data
    assert "unverified_channels" in data


def _fake_social(monkeypatch, *, multi_account: bool, provider: str,
                 accounts: tuple[tuple[str, bool], ...] = (("main", True),)):
    """A fake Social layer. ``accounts`` = connected ``(id, is_default)`` pairs."""
    captured: dict = {}
    flag = multi_account  # class bodies don't close over names they assign

    class FakePublisher:
        name = provider
        supports_media = True
        char_limit = 5000
        multi_account = flag

        async def publish(self, target, post):
            captured["target"] = target
            captured["post"] = post
            return SimpleNamespace(ok=True, url=f"https://social.test/{target or 'default'}",
                                   id="post-1", error=None, requires_auth=False)

    registry = SimpleNamespace(get=lambda name: FakePublisher() if name == provider else None)
    monkeypatch.setattr("navig_social.social.registry.get_publisher_registry",
                        lambda: registry)
    linked = [{"id": a, "label": a.title(), "default": d} for a, d in accounts]
    default = next((a["id"] for a in linked if a["default"]), "")
    monkeypatch.setattr("navig_social.social.accounts.list_accounts", lambda name: linked)
    monkeypatch.setattr("navig_social.social.accounts.default_id", lambda name: default)
    return captured


def test_bridge_binds_the_identity_account_on_multi_account_networks(monkeypatch):
    captured = _fake_social(monkeypatch, multi_account=True, provider="reddit",
                            accounts=(("main", True), ("page-7", False)))
    receipt = social_bridge.publish_to_social(
        content={"meta": {"subreddit": "r/fallback"}},
        body="hello", channel={"platform": "reddit", "meta": {"subreddit": "r/montpellier"}},
        identity={"account_ref": "page-7"},
        destination="https://schema.cx/?ref=devto-community")
    assert receipt["ok"] is True
    assert captured["target"] == "@page-7", "a bound identity must select its account"
    assert receipt["identity_account"] == "page-7"


def test_bridge_refuses_a_non_default_identity_on_single_account_networks(monkeypatch):
    # Regression: a single-account network posted through its default token while the
    # approval named another account — the post went out as the wrong identity.
    captured = _fake_social(monkeypatch, multi_account=False, provider="reddit",
                            accounts=(("main", True), ("page-7", False)))
    receipt = social_bridge.publish_to_social(
        content={"meta": {"subreddit": "r/montpellier"}},
        body="hello", channel={"platform": "reddit", "meta": {"subreddit": "r/montpellier"}},
        identity={"account_ref": "page-7"},
        destination="https://schema.cx/?ref=devto-community")
    assert receipt["ok"] is False and receipt["blocked"] is True
    assert "default account" in receipt["error"]
    assert "target" not in captured, "nothing may be sent through the default token"
    assert receipt["identity_account"] == "page-7"


def test_bridge_publishes_when_the_identity_is_the_default_account(monkeypatch):
    captured = _fake_social(monkeypatch, multi_account=False, provider="reddit")
    receipt = social_bridge.publish_to_social(
        content={"meta": {"subreddit": "r/montpellier"}},
        body="hello", channel={"platform": "reddit", "meta": {"subreddit": "r/montpellier"}},
        identity={"account_ref": "main"},
        destination="https://schema.cx/?ref=devto-community")
    assert receipt["ok"] is True
    assert captured["target"] == "r/montpellier", "single-account networks keep their target"
    assert receipt["identity_account"] == "main"


def test_bridge_refuses_an_identity_whose_account_is_not_connected(monkeypatch):
    captured = _fake_social(monkeypatch, multi_account=True, provider="discord")
    receipt = social_bridge.publish_to_social(
        content={"meta": {}}, body="hello", channel={"platform": "discord"},
        identity={"account_ref": "gone-9"},
        destination="https://schema.cx/")
    assert receipt["ok"] is False and receipt["blocked"] is True
    assert "not connected" in receipt["error"]
    assert "target" not in captured


def test_bridge_selects_by_unique_label_and_keeps_default_as_empty_target(monkeypatch):
    captured = _fake_social(monkeypatch, multi_account=True, provider="discord",
                            accounts=(("main", True), ("page-7", False)))
    receipt = social_bridge.publish_to_social(
        content={"meta": {}}, body="hello", channel={"platform": "discord"},
        identity={"account_ref": "Page-7"},
        destination="https://schema.cx/")
    assert receipt["ok"] is True and captured["target"] == "@page-7"
    social_bridge.publish_to_social(
        content={"meta": {}}, body="hello", channel={"platform": "discord"},
        identity={"account_ref": "main"}, destination="https://schema.cx/")
    assert captured["target"] == "", "the default account publishes with the default target"


def test_bridge_provider_map_covers_devto_channels(monkeypatch):
    # Regression: service.social_provider_for dispatched code-community → devto
    # while the bridge's PROVIDERS lacked the key, so every dev.to publish
    # failed with "no NAVIG Social provider".
    assert social_bridge.PROVIDERS["code-community"] == "devto"
    captured = _fake_social(monkeypatch, multi_account=False, provider="devto")
    receipt = social_bridge.publish_to_social(
        content={"meta": {}}, body="hello",
        channel={"platform": "code-community", "url": "https://dev.to/"},
        identity={"account_ref": None},
        destination="https://schema.cx/?ref=devto-community")
    assert receipt["ok"] is True, receipt.get("error")
    assert captured["target"] == ""
