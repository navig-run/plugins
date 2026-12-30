"""Reviewed form adapters: a map or a refusal, and every failure is a result."""

from __future__ import annotations

import json

import pytest

from navig_distribution import adapters, form_adapter, seed
from navig_distribution.store import DistributionStore

MAP = {
    "channel_id": "newrpg",
    "url": "https://newrpg.com/add-game",
    "reviewed_at": "2026-10-19",
    "reviewed_by": "operator",
    "review_notes": "six-step form; step 1 is the basic info page",
    "fields": [
        {"slot": "title", "selector": "input[name=title]"},
        {"slot": "longDescription", "selector": "textarea[name=description]"},
        {"slot": "url", "selector": "input[name=url]"},
        {"slot": "screenshots", "selector": "input[type=file]"},
    ],
    "submit_selector": "button[type=submit]",
    "completion": {"kind": "url_changes"},
}


class FakeOperator:
    def __init__(self, *, text: str = "", after_url: str = "https://newrpg.com/games/schema") -> None:
        self.filled: list[tuple[str, str]] = []
        self.uploaded: list[tuple[str, list[str]]] = []
        self.submitted = 0
        self.url = "about:blank"
        self.after_url = after_url
        self.text = text

    async def navigate(self, url: str) -> None:
        self.url = url

    async def fill(self, selector: str, value: str) -> None:
        self.filled.append((selector, value))

    async def upload(self, selector: str, paths: list[str]) -> None:
        self.uploaded.append((selector, paths))

    async def preview(self) -> str:
        return "preview"

    async def submit(self, selector: str) -> None:
        self.submitted += 1
        self.url = self.after_url

    async def current_url(self) -> str:
        return self.url

    async def page_text(self) -> str:
        return self.text


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


@pytest.fixture()
def reviewed(tmp_path, monkeypatch):
    """A valid map on disk for one channel, without touching the shipped data dir."""
    directory = tmp_path / "adapters"
    directory.mkdir()
    (directory / "newrpg.json").write_text(json.dumps(MAP), encoding="utf-8")
    monkeypatch.setattr(form_adapter, "ADAPTER_DIR", directory)
    return directory


def _channel(store: DistributionStore, **overrides):
    return {**store.get_channel("newrpg"), "automation_policy": "allowed",
            "risk": "low", "verified_at": "2026-10-18", **overrides}


def _content(store: DistributionStore) -> dict:
    return {"title": "Schema", "meta": {"canonical_url": "https://schema.cx/?ref=newrpg",
                                        "tags": ["civic", "world"]}}


def test_no_map_is_a_refusal_with_a_reason(store):
    result = form_adapter.run_sync(channel=_channel(store), content=_content(store),
                                   body="body", destination="https://newrpg.com/add-game",
                                   identity={"label": "Schema"}, operator=FakeOperator())
    assert result["ok"] is False
    assert result["stage"] == "map"
    assert "no reviewed map" in result["error"]


def test_a_map_missing_its_review_date_is_invalid():
    broken = {**MAP, "reviewed_at": ""}
    errors = form_adapter.validate_map(broken)
    assert any("reviewed_at" in error for error in errors)


def test_a_map_must_fill_a_title_and_use_known_slots():
    broken = {**MAP, "fields": [{"slot": "nickname", "selector": "input"}]}
    errors = form_adapter.validate_map(broken)
    assert any("nickname" in error for error in errors)
    assert any("title" in error for error in errors)


def test_availability_requires_both_a_map_and_permission(store, reviewed):
    assert form_adapter.available(_channel(store)) is True
    assert form_adapter.available(_channel(store, automation_policy="unknown")) is False
    assert form_adapter.available(_channel(store, id="crazygames")) is False


def test_a_reviewed_run_fills_uploads_and_submits(store, reviewed):
    operator = FakeOperator()
    result = form_adapter.run_sync(
        channel=_channel(store), content=_content(store),
        body="Schema is a persistent civic world.",
        destination="https://newrpg.com/add-game", identity={"label": "Schema"},
        operator=operator, assets=[{"path": "C:/tmp/cover.png", "role": "cover"}])

    assert result["ok"] is True
    assert result["stage"] == "submitted"
    assert result["published"] is False  # submission is not publication
    selectors = [selector for selector, _value in operator.filled]
    assert "input[name=title]" in selectors
    assert "textarea[name=description]" in selectors
    assert operator.uploaded[0][1] == ["C:/tmp/cover.png"]
    assert operator.submitted == 1


def test_a_challenge_is_a_stop_not_a_retry(store, reviewed):
    operator = FakeOperator(text="Please verify you are human to continue")
    result = form_adapter.run_sync(
        channel=_channel(store), content=_content(store), body="body",
        destination="https://newrpg.com/add-game", identity={"label": "Schema"},
        operator=operator)
    assert result["ok"] is False
    assert result["stage"] == "challenge"
    assert operator.submitted == 0


def test_manual_mode_never_opens_a_form(store, reviewed):
    result = form_adapter.run_sync(
        channel=_channel(store), content=_content(store), body="body",
        destination="https://newrpg.com/add-game", identity={"label": "Schema"},
        operator=FakeOperator(), mode="manual")
    assert result["ok"] is False
    assert result["stage"] == "safety"


def test_destination_drift_is_refused(store, reviewed):
    result = form_adapter.run_sync(
        channel=_channel(store), content=_content(store), body="body",
        destination="https://elsewhere.test/form", identity={"label": "Schema"},
        operator=FakeOperator())
    assert result["ok"] is False
    assert result["stage"] == "safety"


def test_an_empty_preview_refuses_to_submit(store, reviewed):
    class NoPreview(FakeOperator):
        async def preview(self) -> str:
            return "   "

    operator = NoPreview()
    result = form_adapter.run_sync(
        channel=_channel(store), content=_content(store), body="body",
        destination="https://newrpg.com/add-game", identity={"label": "Schema"},
        operator=operator)
    assert result["ok"] is False
    assert result["stage"] == "preview"
    assert operator.submitted == 0


def test_shipped_maps_directory_is_empty_or_valid():
    for record in form_adapter.maps():
        assert record["ok"], f"a shipped map is invalid: {record}"


def test_publishing_without_an_operator_says_what_is_missing(store, reviewed, monkeypatch):
    from navig_distribution import policy, service

    store.save_channel(_channel(store))
    service.recompute_project("schema", store)
    service.set_channel_mode("schema", "newrpg", mode=policy.APPROVAL, store=store)
    content = service.create_content({
        "project_id": "schema", "channel_id": "newrpg",
        "title": "A persistent world on the map of your city",
        "blocks": [{"kind": "headline", "text": "A persistent world on the map of your city"},
                   {"kind": "paragraph", "text": "Schema is a persistent civic world over real cities."},
                   {"kind": "cta", "text": "https://schema.cx/?ref=newrpg"}],
        "meta": {"canonical_url": "https://schema.cx/?ref=newrpg"},
    }, store)
    publication = service.prepare_publication({
        "project_id": "schema", "channel_id": "newrpg",
        "content_id": content["id"], "identity_id": "world-schema"}, store)["publication"]
    service.approve_publication(publication["id"], by="tests", store=store)

    result = service.publish(publication["id"], store=store)
    assert result["ok"] is False
    assert result.get("needs_operator") is True
    assert "authorized browser profile" in result["error"]


def test_cdp_safety_still_guards_the_engine():
    with pytest.raises(adapters.CdpSafetyError):
        adapters.assert_cdp_safety(mode="approval",
                                   channel={"automation_policy": "unknown", "status": "VERIFIED"},
                                   destination="https://x.test", approved_destination=None,
                                   debug_port=None)


def test_a_reviewed_run_through_publish_opens_the_form_not_the_promoted_page(store, reviewed, tmp_path):
    """The publication's stored destination is the promoted link; the form run must
    still navigate to (and safety-compare) the channel's submission URL."""
    from navig_distribution import policy, service

    store.save_channel(_channel(store))
    service.recompute_project("schema", store)
    content = service.create_content({
        "project_id": "schema", "channel_id": "newrpg", "title": "Schema",
        "blocks": [{"kind": "headline", "text": "Schema"},
                   {"kind": "intro", "text": (
                       "Schema is a persistent civic world laid over the map of real cities. "
                       "Citizens join a Zone, accept a Mission and submit Proof for review.")}],
        "meta": {"canonical_url": "https://schema.cx/?ref=newrpg"},
    }, store)
    publication = service.prepare_publication({
        "project_id": "schema", "channel_id": "newrpg",
        "content_id": content["id"], "identity_id": "world-schema"}, store)["publication"]
    service.set_channel_mode("schema", "newrpg", mode=policy.APPROVAL, store=store)
    service.approve_publication(publication["id"], by="tests", store=store)

    operator = FakeOperator()
    result = service.publish(publication["id"], store=store, evidence_dir=tmp_path,
                             form_operator=operator)

    assert "destination changed" not in str(result.get("error") or ""), result
    assert operator.submitted == 1
    assert ("input[name=url]", "https://schema.cx/?ref=newrpg") in operator.filled
