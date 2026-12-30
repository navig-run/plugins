"""Deck route smoke tests — the surface the OS app calls, without a server."""

from __future__ import annotations

import json

import pytest

aiohttp = pytest.importorskip("aiohttp")

from navig_distribution import deck_routes, seed  # noqa: E402
from navig_distribution.store import DistributionStore, reset_store  # noqa: E402


class FakeRequest:
    """The smallest thing that looks like an aiohttp request to our handlers."""

    def __init__(self, *, query=None, match_info=None, body=None):
        self.query = query or {}
        self.match_info = match_info or {}
        self.headers = {}
        self._body = body

    async def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


def _payload(response) -> dict:
    return json.loads(response.body)


@pytest.fixture()
def store(tmp_path, monkeypatch) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    import navig_distribution.store as store_mod

    monkeypatch.setattr(store_mod, "_store", s)
    yield s
    reset_store()


async def test_overview_route_answers_the_deck_envelope(store):
    response = await deck_routes.handle_overview(FakeRequest())
    payload = _payload(response)
    assert response.status == 200
    assert payload["ok"] is True
    assert payload["data"]["totals"]["channels"] == 145


async def test_channels_route_is_project_scoped(store):
    response = await deck_routes.handle_channels(FakeRequest(query={"project": "navig", "limit": "5"}))
    payload = _payload(response)
    assert payload["ok"] is True
    channels = payload["data"]["channels"]
    assert channels, "the dataset must return channels"
    assert all(channel["eligibility"]["project_id"] == "navig" for channel in channels)


async def test_plan_route_returns_ranked_rows(store):
    response = await deck_routes.handle_plan(FakeRequest(match_info={"id": "schema"}, query={"limit": "5"}))
    payload = _payload(response)
    assert payload["ok"] is True
    rows = payload["data"]["rows"]
    assert len(rows) == 5
    assert [row["fit_score"] for row in rows] == sorted((row["fit_score"] for row in rows), reverse=True)


async def test_a_missing_channel_is_a_404_with_a_machine_code(store):
    response = await deck_routes.handle_channel_get(FakeRequest(match_info={"id": "does-not-exist"}))
    payload = _payload(response)
    assert response.status == 404
    assert payload["ok"] is False
    assert payload["code"] == "not_found"


async def test_prepare_then_publish_a_manual_destination_over_http(store):
    import navig_distribution.service as service

    content = service.create_content({"project_id": "schema", "channel_id": "newrpg"}, store)
    prepared = await deck_routes.handle_publication_prepare(FakeRequest(body={
        "project_id": "schema", "channel_id": "newrpg",
        "content_id": content["id"], "identity_id": "world-schema",
    }))
    publication = _payload(prepared)["data"]["publication"]
    assert publication["mode"] == "manual"

    published = await deck_routes.handle_publication_publish(
        FakeRequest(match_info={"id": publication["id"]}))
    data = _payload(published)["data"]
    assert data["published"] is False
    assert "Manual publication" in data["manual_package"]


async def test_the_route_table_is_pinned():
    table = deck_routes.routes_snapshot()
    assert len(table) == 53
    assert all(entry["path"].startswith("/api/deck/distribution") for entry in table)
    assert {"method": "POST", "path": "/api/deck/distribution/publications/{id}/approve"} in table
    assert {"method": "POST", "path": "/api/deck/distribution/publications/{id}/revoke"} in table
    assert {"method": "POST", "path": "/api/deck/distribution/telegram/post"} in table


async def test_a_validation_error_maps_to_422(store):
    response = await deck_routes.handle_analytics(FakeRequest(query={}))
    payload = _payload(response)
    assert response.status == 422
    assert payload["code"] == "validation_failed"


async def test_register_and_the_snapshot_cannot_drift():
    """register()'s literal and routes_snapshot()'s literal were two lists that
    could disagree silently (a route added to one only stayed invisible)."""
    mounts: list[tuple[str, str]] = []

    class FakeRouter:
        def add_get(self, path, handler):
            mounts.append(("GET", path))

        def add_post(self, path, handler):
            mounts.append(("POST", path))

        def add_patch(self, path, handler):
            mounts.append(("PATCH", path))

        def add_put(self, path, handler):
            mounts.append(("PUT", path))

        def add_delete(self, path, handler):
            mounts.append(("DELETE", path))

    class FakeApp:
        router = FakeRouter()

    deck_routes.register(FakeApp())
    snapshot = {(e["method"], e["path"]) for e in deck_routes.routes_snapshot()}
    assert set(mounts) == snapshot, (
        f"route drift: register-only={sorted(set(mounts) - snapshot)} "
        f"snapshot-only={sorted(snapshot - set(mounts))}"
    )
