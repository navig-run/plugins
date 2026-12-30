"""Telegram outreach deck routes — the HTTP surface the OS app calls, with no network.

The transport is never reached: blocked/dry-run posts stop at the gate, a
website post returns a manual package, and ``verify`` runs against a fake fetch.
Every route is mounted through ``register`` so the module gate is exercised too.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

aiohttp = pytest.importorskip("aiohttp")
from aiohttp import web  # noqa: E402
from navig_distribution import deck_routes  # noqa: E402
from navig_distribution import telegram_outreach as outreach  # noqa: E402

TELEGRAM_BASE = "/api/deck/distribution/telegram"
TELEGRAM_PATHS = {
    f"{TELEGRAM_BASE}/accounts",
    f"{TELEGRAM_BASE}/targets",
    f"{TELEGRAM_BASE}/drafts",
    f"{TELEGRAM_BASE}/review",
    f"{TELEGRAM_BASE}/approve",
    f"{TELEGRAM_BASE}/reject",
    f"{TELEGRAM_BASE}/post",
    f"{TELEGRAM_BASE}/verify",
    f"{TELEGRAM_BASE}/status",
}


class FakeRequest:
    """The smallest thing that looks like an aiohttp request to our handlers."""

    def __init__(self, *, query: dict[str, str] | None = None,
                 match_info: dict[str, str] | None = None, body: Any = None) -> None:
        self.query = query or {}
        self.match_info = match_info or {}
        self.headers: dict[str, str] = {}
        self._body = body

    async def json(self) -> Any:
        if self._body is None:
            raise ValueError("no body")
        return self._body


def _payload(response: Any) -> dict[str, Any]:
    return json.loads(response.body)


@pytest.fixture()
def telegram_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "telegram.json"
    monkeypatch.setenv("NAVIG_DISTRIBUTION_TELEGRAM_CONFIG", str(path))
    return path


@pytest.fixture()
def no_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any attempt to reach Telegram fails the test instead of the network."""

    def forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the route must not reach a Telegram transport")

    monkeypatch.setattr(outreach, "_send_message", forbid)
    monkeypatch.setattr(outreach, "_fetch_messages", forbid)


def _seed(path: Path, body: str = "Hello from the desk") -> dict[str, Any]:
    """One old (past warmup) account, one group and one queued draft."""
    cfg = outreach.load_config(path)
    outreach.add_account(
        "owner", created_at="2026-01-01T00:00:00Z", daily_limit=5,
        spacing_min_minutes=5, spacing_max_minutes=10, config=cfg, path=path,
    )
    target = outreach.add_target(
        "schema", "@schema_chat", title="Schema chat", config=cfg, path=path,
    )
    draft = outreach.create_draft("schema", target["id"], body, config=cfg, path=path)
    return {"config": cfg, "target": target, "draft": draft}


def _routes() -> list[tuple[str, str, Any]]:
    app = web.Application()
    deck_routes.register(app)
    found = []
    for route in app.router.routes():
        info = route.resource.get_info() if route.resource else {}
        path = info.get("path") or info.get("formatter") or ""
        if path.startswith(TELEGRAM_BASE) and route.method != "HEAD":
            found.append((route.method, path, route.handler))
    return found


def _handler_for(suffix: str) -> Any:
    for _method, path, handler in _routes():
        if path == f"{TELEGRAM_BASE}{suffix}":
            return handler
    raise AssertionError(f"no route mounted for {suffix}")


class _Registry:
    def __init__(self, enabled: bool) -> None:
        self._enabled = enabled

    def is_enabled(self, _module_id: str) -> bool:
        return self._enabled


# ── mounting and the module gate ────────────────────────────────────────────

def test_every_telegram_route_is_mounted_and_module_gated():
    routes = _routes()
    assert len(routes) == 12
    assert {path for _method, path, _handler in routes} == TELEGRAM_PATHS
    for _method, path, handler in routes:
        assert getattr(handler, "__navig_required_module__", None) == "distribution", (
            f"{path} is not gated on the distribution module"
        )


async def test_a_disabled_module_answers_403(monkeypatch: pytest.MonkeyPatch):
    import navig.modules.registry as registry

    monkeypatch.setattr(registry, "get_registry", lambda: _Registry(False))
    response = await _handler_for("/status")(FakeRequest())

    payload = _payload(response)
    assert response.status == 403
    assert payload["ok"] is False
    assert payload["error"] == "module_disabled"
    assert payload["module"] == "distribution"


async def test_an_enabled_module_reaches_the_handler(
    telegram_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    import navig.modules.registry as registry

    monkeypatch.setattr(registry, "get_registry", lambda: _Registry(True))
    response = await _handler_for("/status")(FakeRequest())

    payload = _payload(response)
    assert response.status == 200
    assert payload["ok"] is True
    assert payload["data"]["config_path"] == str(telegram_path)


# ── errors ──────────────────────────────────────────────────────────────────

async def test_an_unknown_draft_is_a_404(telegram_path: Path, no_transport: None):
    outreach.load_config(telegram_path)
    for handler in (
        deck_routes.handle_telegram_approve,
        deck_routes.handle_telegram_reject,
        deck_routes.handle_telegram_post,
    ):
        response = await handler(FakeRequest(body={"draft_id": "draft-missing"}))
        payload = _payload(response)
        assert response.status == 404, handler.__name__
        assert payload["ok"] is False
        assert payload["code"] == "not_found"


async def test_validation_errors_map_to_422(telegram_path: Path, no_transport: None):
    response = await deck_routes.handle_telegram_account_save(FakeRequest(body={
        "name": "owner", "spacing_min": 10, "spacing_max": 5,
    }))
    assert response.status == 422
    assert _payload(response)["code"] == "validation_failed"

    response = await deck_routes.handle_telegram_target_save(
        FakeRequest(body={"target": "@orphan_chat"}))
    assert response.status == 422
    assert _payload(response)["code"] == "validation_failed"

    response = await deck_routes.handle_telegram_post(FakeRequest(body={}))
    assert response.status == 422
    assert _payload(response)["code"] == "validation_failed"

    _seed(telegram_path)
    response = await deck_routes.handle_telegram_draft_create(
        FakeRequest(body={"target": "@schema_chat"}))
    assert response.status == 422
    assert "body" in _payload(response)["error"]


# ── accounts and quota ──────────────────────────────────────────────────────

async def test_accounts_route_returns_the_registry_and_todays_quota(telegram_path: Path):
    _seed(telegram_path)
    response = await deck_routes.handle_telegram_accounts(FakeRequest())

    payload = _payload(response)
    assert response.status == 200
    assert payload["ok"] is True
    accounts = payload["data"]["accounts"]
    quota = payload["data"]["quota"]
    assert [row["name"] for row in accounts] == ["owner"]
    assert accounts[0]["spacing_min_minutes"] == 5
    assert quota["accounts"][0]["account"] == "owner"
    assert quota["accounts"][0]["limit"] == 5
    assert quota["accounts"][0]["remaining"] == 5
    assert quota["accounts"][0]["warmup"] is False


async def test_accounts_route_never_returns_the_api_hash(telegram_path: Path):
    cfg = outreach.load_config(telegram_path)
    outreach.add_account(
        "owner", api_id=123, api_hash="super-secret",
        created_at="2026-01-01T00:00:00Z", config=cfg, path=telegram_path,
    )

    response = await deck_routes.handle_telegram_accounts(FakeRequest())

    row = _payload(response)["data"]["accounts"][0]
    assert row["api_id"] == 123
    assert row["api_hash"] is None, "the secret stays in the config/vault"
    assert row["has_api_hash"] is True
    assert "super-secret" not in response.text


async def test_account_save_adds_then_toggles_without_resetting_limits(telegram_path: Path):
    response = await deck_routes.handle_telegram_account_save(FakeRequest(body={
        "name": "owner", "daily_limit": 7, "spacing_min": 3, "spacing_max": 6,
        "warmup": False,
    }))
    payload = _payload(response)
    assert response.status == 201
    assert payload["data"]["account"]["daily_limit"] == 7
    assert payload["data"]["account"]["enabled"] is True

    response = await deck_routes.handle_telegram_account_save(
        FakeRequest(body={"name": "owner", "enabled": False}))
    payload = _payload(response)
    assert response.status == 200
    assert payload["data"]["account"]["enabled"] is False
    assert payload["data"]["account"]["daily_limit"] == 7, "omitted fields keep their value"
    assert payload["data"]["account"]["spacing_min_minutes"] == 3

    response = await deck_routes.handle_telegram_account_save(
        FakeRequest(body={"enable": "owner"}))
    assert _payload(response)["data"]["account"]["enabled"] is True


# ── targets ─────────────────────────────────────────────────────────────────

async def test_targets_route_registers_filters_and_toggles(telegram_path: Path):
    response = await deck_routes.handle_telegram_target_save(FakeRequest(body={
        "project": "schema", "target": "https://t.me/MyGroup", "kind": "telegram_group",
        "title": "My group", "language": "ru", "daily_limit": 2, "cooldown_days": 14,
        "rules": "only on Fridays",
    }))
    payload = _payload(response)
    assert response.status == 200
    target = payload["data"]["target"]
    assert target["target"] == "@mygroup", "a t.me link normalises"
    assert target["title"] == "My group"
    assert target["rules_note"] == "only on Fridays"
    assert target["daily_limit"] == 2
    assert target["cooldown_days"] == 14

    response = await deck_routes.handle_telegram_target_save(
        FakeRequest(body={"target": target["id"], "enabled": False}))
    assert _payload(response)["data"]["target"]["enabled"] is False

    response = await deck_routes.handle_telegram_targets(
        FakeRequest(query={"project": "schema"}))
    rows = _payload(response)["data"]["targets"]
    assert [row["id"] for row in rows] == [target["id"]]

    response = await deck_routes.handle_telegram_targets(
        FakeRequest(query={"project": "other"}))
    assert _payload(response)["data"]["targets"] == []


# ── drafts, approval and review ─────────────────────────────────────────────

async def test_a_draft_is_queued_with_a_stable_variant_and_listed(telegram_path: Path):
    _seed(telegram_path)
    variants = ["alpha", "beta", "gamma"]
    response = await deck_routes.handle_telegram_draft_create(FakeRequest(body={
        "project": "schema", "target": "@schema_chat",
        "variants": variants, "variant_key": "draft-stable",
    }))

    payload = _payload(response)
    assert response.status == 201
    draft = payload["data"]["draft"]
    assert draft["body"] in variants, "the variant is selected server-side"
    assert draft["state"] == "draft"
    assert draft["target_id"] == payload["data"]["target"]["id"]

    response = await deck_routes.handle_telegram_drafts(
        FakeRequest(query={"project": "schema"}))
    drafts = _payload(response)["data"]["drafts"]
    assert drafts[-1]["id"] == draft["id"], "the new draft is at the end of the queue"
    assert drafts[-1]["state"] == "draft"
    assert len(drafts) == 2, "the seed already queued one"


async def test_review_dry_run_previews_without_touching_the_transport(
    telegram_path: Path, no_transport: None,
):
    seeded = _seed(telegram_path)
    response = await deck_routes.handle_telegram_review(FakeRequest(body={
        "draft_id": seeded["draft"]["id"], "dry_run": True,
    }))

    payload = _payload(response)
    assert response.status == 200
    assert payload["data"]["count"] == 1
    receipt = payload["data"]["receipts"][0]
    assert receipt["dry_run"] is True
    assert receipt["chat"] == "me"
    assert receipt["draft"]["id"] in receipt["text"]
    assert "Hello from the desk" in receipt["text"]
    assert outreach.find_draft(seeded["config"], seeded["draft"]["id"])["state"] == "draft"


async def test_approve_and_reject_are_recorded(telegram_path: Path):
    seeded = _seed(telegram_path)

    response = await deck_routes.handle_telegram_approve(FakeRequest(body={
        "draft_id": seeded["draft"]["id"], "note": "read it on the phone",
    }))
    draft = _payload(response)["data"]["draft"]
    assert response.status == 200
    assert draft["state"] == "approved"
    assert draft["reviewer_note"] == "read it on the phone"
    assert draft["approved_hash"]

    target = seeded["target"]
    rejected = outreach.create_draft("schema", target["id"], "Another take",
                                     config=seeded["config"], path=telegram_path)
    response = await deck_routes.handle_telegram_reject(FakeRequest(body={
        "draft_id": rejected["id"], "note": "off-brand",
    }))
    draft = _payload(response)["data"]["draft"]
    assert draft["state"] == "rejected"
    assert draft["reviewer_note"] == "off-brand"


# ── posting: the gate is the only door ──────────────────────────────────────

async def test_post_refuses_a_draft_that_is_not_approved(
    telegram_path: Path, no_transport: None,
):
    seeded = _seed(telegram_path)
    response = await deck_routes.handle_telegram_post(
        FakeRequest(body={"draft_id": seeded["draft"]["id"]}))

    payload = _payload(response)
    assert response.status == 409
    assert payload["ok"] is False
    assert payload["code"] == "gate_blocked"
    blockers = payload["details"]["gate"]["blockers"]
    assert any(item["check"] == "approval" for item in blockers), blockers
    assert payload["details"]["draft"]["state"] == "draft"
    fresh = outreach.load_config(telegram_path)
    assert outreach.find_draft(fresh, seeded["draft"]["id"])["state"] == "draft"
    assert outreach.list_posts(config=fresh) == []


async def test_post_dry_run_reports_the_gate_without_sending_or_writing(
    telegram_path: Path, no_transport: None,
):
    seeded = _seed(telegram_path)
    outreach.approve(seeded["draft"]["id"], config=seeded["config"], path=telegram_path)
    before = telegram_path.read_text(encoding="utf-8")

    response = await deck_routes.handle_telegram_post(FakeRequest(body={
        "draft_id": seeded["draft"]["id"], "dry_run": True,
    }))

    payload = _payload(response)
    assert response.status == 200
    assert payload["data"]["ok"] is True
    assert payload["data"]["dry_run"] is True
    assert payload["data"]["gate"]["ok"] is True
    assert payload["data"]["would_send"]["text"] == "Hello from the desk"
    assert telegram_path.read_text(encoding="utf-8") == before, "a dry run writes nothing"
    assert outreach.list_posts(config=outreach.load_config(telegram_path)) == []


async def test_a_website_target_returns_a_manual_package_then_records_the_url(
    telegram_path: Path, no_transport: None,
):
    seeded = _seed(telegram_path)
    cfg = seeded["config"]
    target = outreach.add_target("schema", "https://schema.cx/submit", kind="website",
                                 title="Schema submit page", config=cfg, path=telegram_path)
    draft = outreach.create_draft("schema", target["id"], "Please list Schema.",
                                  config=cfg, path=telegram_path)
    outreach.approve(draft["id"], config=cfg, path=telegram_path)

    response = await deck_routes.handle_telegram_post(
        FakeRequest(body={"draft_id": draft["id"]}))
    payload = _payload(response)
    assert response.status == 200
    assert payload["data"]["manual"] is True
    assert payload["data"]["package"]["body"] == "Please list Schema."
    assert outreach.list_posts(config=cfg) == []

    response = await deck_routes.handle_telegram_post(FakeRequest(body={
        "draft_id": draft["id"], "url": "https://schema.cx/live/schema",
    }))
    payload = _payload(response)
    assert response.status == 200
    assert payload["data"]["published"] is True
    assert payload["data"]["post"]["canonical_url"] == "https://schema.cx/live/schema"
    assert outreach.list_posts(config=outreach.load_config(telegram_path))[0]["status"] == "posted"


async def test_a_transport_failure_is_a_502_and_the_journal_says_error(
    telegram_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    seeded = _seed(telegram_path)
    outreach.approve(seeded["draft"]["id"], config=seeded["config"], path=telegram_path)

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise outreach.TelegramUnavailable("telethon is not installed")

    monkeypatch.setattr(outreach, "_send_message", fail)
    response = await deck_routes.handle_telegram_post(
        FakeRequest(body={"draft_id": seeded["draft"]["id"]}))

    payload = _payload(response)
    assert response.status == 502
    assert payload["code"] == "telegram_failed"
    assert payload["details"]["post"]["status"] == "error"
    fresh = outreach.load_config(telegram_path)
    assert outreach.find_draft(fresh, seeded["draft"]["id"])["state"] == "failed"


# ── verify and status ───────────────────────────────────────────────────────

async def test_verify_marks_a_missing_message_deleted(
    telegram_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    seeded = _seed(telegram_path)
    cfg = seeded["config"]
    cfg["posts"].append({
        "id": "post-seed",
        "draft_id": seeded["draft"]["id"],
        "target_id": seeded["target"]["id"],
        "project_id": "schema",
        "account": "owner",
        "chat": "@schema_chat",
        "chat_id": -1001,
        "message_id": 1,
        "message_url": "https://t.me/schema_chat/1",
        "canonical_url": "https://schema.cx/",
        "content_hash": outreach.content_hash("Hello from the desk"),
        "posted_at": "2026-10-20T12:00:00Z",
        "status": "posted",
        "error": None,
    })
    outreach._save(cfg, telegram_path)
    monkeypatch.setattr(
        outreach, "_fetch_messages",
        lambda _account, chats: {chat: [None] for chat in chats},
    )

    response = await deck_routes.handle_telegram_verify(FakeRequest())

    payload = _payload(response)
    assert response.status == 200
    assert payload["data"]["checked"] == 1
    assert payload["data"]["deleted"] == 1
    assert payload["data"]["posts"][0]["status"] == "deleted"
    fresh = outreach.load_config(telegram_path)
    assert outreach.list_posts(config=fresh)[0]["status"] == "deleted"


async def test_status_route_summarises_the_queue(telegram_path: Path):
    seeded = _seed(telegram_path)
    response = await deck_routes.handle_telegram_status(FakeRequest())

    payload = _payload(response)
    assert response.status == 200
    data = payload["data"]
    assert data["config_path"] == str(telegram_path)
    assert data["accounts"] == 1
    assert data["enabled_accounts"] == 1
    assert data["targets"] == 1
    assert data["drafts_by_state"] == {"draft": 1}
    assert data["pending_review"] == []
    assert data["approved"] == []
    assert data["next_step"]
    assert data["quota"][0]["account"] == "owner"
    assert seeded["draft"]["id"]


async def test_verify_with_nothing_posted_does_not_open_a_transport(
    telegram_path: Path, no_transport: None,
):
    _seed(telegram_path)
    response = await deck_routes.handle_telegram_verify(FakeRequest())
    payload = _payload(response)
    assert response.status == 200
    assert payload["data"] == {"ok": True, "checked": 0, "deleted": 0,
                               "errors": [], "posts": []}


# ── approve covers the words the screen showed ──────────────────────────────

async def test_approve_refuses_a_stale_text_version(telegram_path: Path, no_transport: None):
    draft_id = _seed(telegram_path)["draft"]["id"]
    listed = _payload(await deck_routes.handle_telegram_drafts(FakeRequest()))
    shown = listed["data"]["drafts"][0]["text_version"]
    cfg = outreach.load_config(telegram_path)
    outreach.find_draft(cfg, draft_id)["body"] = "Words nobody read"
    outreach._save(cfg, telegram_path)

    response = await deck_routes.handle_telegram_approve(
        FakeRequest(body={"draft_id": draft_id, "text_version": shown}))

    assert response.status == 409
    assert _payload(response)["code"] == "stale_draft"
    saved = outreach.find_draft(outreach.load_config(telegram_path), draft_id)
    assert saved["state"] == "draft" and not saved.get("approved_hash")


@pytest.mark.parametrize("send_version", [True, False])
async def test_approve_accepts_a_current_or_absent_text_version(
    telegram_path: Path, no_transport: None, send_version: bool,
):
    draft_id = _seed(telegram_path)["draft"]["id"]
    body = {"draft_id": draft_id}
    if send_version:
        listed = _payload(await deck_routes.handle_telegram_drafts(FakeRequest()))
        body["text_version"] = listed["data"]["drafts"][0]["text_version"]

    response = await deck_routes.handle_telegram_approve(FakeRequest(body=body))

    assert response.status == 200
    assert _payload(response)["data"]["draft"]["state"] == "approved"
