"""`draft` / `bulk` must never silently revise a live listing (PR #757 review)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from navig_ebay.commands import ebay as cmd
from navig_ebay.engine.models import EbayError


@pytest.fixture()
def calls(monkeypatch):
    log: list[str] = []
    state = {"offers": []}
    monkeypatch.setattr(cmd.item_schema, "load_item_file", lambda p: {"sku": "flipper-01"})
    monkeypatch.setattr(cmd.item_schema, "validate", lambda spec: [])
    monkeypatch.setattr(cmd.item_schema, "restriction_warnings", lambda spec: [])
    monkeypatch.setattr(cmd.item_schema, "to_inventory_item_payload", lambda spec, image_urls: {})
    monkeypatch.setattr(cmd.item_schema, "to_offer_payload", lambda spec, config: {})
    monkeypatch.setattr(cmd.images, "ensure_hosted_urls",
                        lambda auth, urls: log.append("images") or [])
    monkeypatch.setattr(cmd.inventory, "create_or_replace",
                        lambda client, sku, payload: log.append("inventory"))
    monkeypatch.setattr(cmd.offers, "get_for_sku", lambda client, sku: state["offers"])
    monkeypatch.setattr(cmd.offers, "update", lambda client, oid, payload: log.append(f"update:{oid}"))
    monkeypatch.setattr(cmd.offers, "create", lambda client, payload: log.append("create") or "new")
    return SimpleNamespace(log=log, state=state)


_AUTH = SimpleNamespace(config=None)


def test_draft_refuses_a_published_offer_before_any_write(calls):
    calls.state["offers"] = [{"offerId": "o1", "status": "PUBLISHED", "listing": {"listingId": "L1"}}]
    with pytest.raises(EbayError, match="live listing"):
        cmd._draft_one(_AUTH, object(), Path("item.yaml"))
    assert calls.log == []  # no image upload, no inventory replace, no offer update


def test_live_edit_opt_in_revises_the_published_offer(calls):
    calls.state["offers"] = [{"offerId": "o1", "status": "PUBLISHED"}]
    res = cmd._draft_one(_AUTH, object(), Path("item.yaml"), live_edit=True)
    assert res["offerId"] == "o1"
    assert calls.log == ["images", "inventory", "update:o1"]


def test_an_unpublished_offer_is_still_updated_by_draft(calls):
    calls.state["offers"] = [{"offerId": "o2", "status": "UNPUBLISHED"}]
    cmd._draft_one(_AUTH, object(), Path("item.yaml"))
    assert calls.log == ["images", "inventory", "update:o2"]


def test_bulk_exits_nonzero_when_any_item_fails(monkeypatch, tmp_path):
    import typer

    (tmp_path / "a.yaml").write_text("sku: a\n", encoding="utf-8")
    (tmp_path / "b.yaml").write_text("sku: b\n", encoding="utf-8")
    monkeypatch.setattr(cmd, "_auth", lambda: _AUTH)
    monkeypatch.setattr(cmd, "_client", lambda token_kind="user": object())

    def draft(auth, client, path, *, publish=False, live_edit=False):
        if path.name == "b.yaml":
            raise EbayError("invalid item")
        return {"sku": "a", "offerId": "o1", "listingId": None}

    monkeypatch.setattr(cmd, "_draft_one", draft)
    with pytest.raises(typer.Exit) as exc:
        cmd.bulk(tmp_path)
    assert exc.value.exit_code == 1


def test_bulk_returns_normally_when_every_item_succeeds(monkeypatch, tmp_path):
    (tmp_path / "a.yaml").write_text("sku: a\n", encoding="utf-8")
    monkeypatch.setattr(cmd, "_auth", lambda: _AUTH)
    monkeypatch.setattr(cmd, "_client", lambda token_kind="user": object())
    monkeypatch.setattr(
        cmd, "_draft_one",
        lambda auth, client, path, *, publish=False, live_edit=False:
            {"sku": "a", "offerId": "o1", "listingId": None},
    )
    cmd.bulk(tmp_path)  # no typer.Exit
