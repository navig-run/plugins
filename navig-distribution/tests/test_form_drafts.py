"""Form-map drafts: a read-only inspection becomes a review draft, never a usable map."""

from __future__ import annotations

import asyncio
import json

import pytest

from navig_distribution import form_adapter, seed
from navig_distribution.store import DistributionStore

INSPECTION = {
    "url": "https://newrpg.com/add-game",
    "title": "Add a game",
    "forms": 1,
    "challenge": False,
    "fields": [
        {"tag": "input", "type": "text", "name": "game_name", "id": "", "label": "Game name",
         "required": True, "multiple": False, "selector": "input[name=\"game_name\"]"},
        {"tag": "input", "type": "text", "name": "website", "id": "", "label": "Website",
         "required": False, "multiple": False, "selector": "input[name=\"website\"]"},
        {"tag": "textarea", "type": "textarea", "name": "about", "id": "about", "label": "About",
         "required": True, "multiple": False, "selector": "#about"},
        {"tag": "input", "type": "file", "name": "shots", "id": "", "label": "Screenshots",
         "required": False, "multiple": True, "selector": "input[name=\"shots\"]"},
        {"tag": "input", "type": "text", "name": "nickname", "id": "", "label": "Your nickname",
         "required": False, "multiple": False, "selector": "input[name=\"nickname\"]"},
    ],
    "submits": [{"selector": "button[type=submit]", "text": "Send"}],
}


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


def _draft(store):
    return form_adapter.draft_map(channel=store.get_channel("newrpg"), inspection=INSPECTION,
                                  inspected_at="2026-10-25")


def test_a_draft_is_never_a_usable_map(store):
    draft = _draft(store)
    errors = form_adapter.validate_map(draft)
    assert errors, "a draft must fail validation until a person reviews it"
    assert "reviewed_at is required" in errors and "submit_selector is required" in errors
    assert all("slot" not in field for field in draft["fields"])


def test_suggestions_follow_type_then_words_and_never_repeat_a_slot(store):
    slots = {f["selector"]: f["suggested_slot"] for f in _draft(store)["fields"]}
    assert slots["input[name=\"game_name\"]"] == "title"
    assert slots["input[name=\"website\"]"] == "url"
    assert slots["#about"] == "longDescription"
    assert slots["input[name=\"shots\"]"] == "screenshots"
    # "nickname" matches the title hint, but title is taken — no duplicate guess.
    assert slots["input[name=\"nickname\"]"] is None


def test_a_reviewed_draft_validates(store):
    draft = _draft(store)
    draft["fields"] = [{"slot": f["suggested_slot"], "selector": f["selector"]}
                       for f in draft["fields"] if f["suggested_slot"]]
    draft.update(reviewed_at="2026-10-25", reviewed_by="operator",
                 review_notes="one-page form", submit_selector="button[type=submit]")
    assert form_adapter.validate_map(draft) == []


def test_the_draft_records_what_was_seen(store):
    meta = _draft(store)["draft"]
    assert meta["page_title"] == "Add a game" and meta["inspected_at"] == "2026-10-25"
    assert meta["challenge_seen"] is False
    assert meta["automation_policy"] == str(store.get_channel("newrpg").get("automation_policy"))


class _FakeOperator:
    def __init__(self) -> None:
        self.visited: list[str] = []

    async def navigate(self, url: str) -> None:
        self.visited.append(url)

    async def inspect_form(self) -> dict:
        return INSPECTION


def _cli(monkeypatch, store, operator):
    from typer.testing import CliRunner

    from navig_distribution import cdp_operator
    from navig_distribution.commands import distribution as commands_mod

    monkeypatch.setattr(commands_mod, "_store", lambda: store)
    monkeypatch.setattr(cdp_operator.CdpFormOperator, "for_profile",
                        classmethod(lambda cls, profile, **kw: operator))

    async def _no_wait(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_wait)
    return CliRunner(), commands_mod.distribution_app


def test_cli_draft_writes_the_file_and_never_fills_anything(tmp_path, monkeypatch, store):
    operator = _FakeOperator()
    runner, app = _cli(monkeypatch, store, operator)
    out = tmp_path / "newrpg.draft.json"
    result = runner.invoke(app, ["draft-map", "newrpg", "--profile", "auto",
                                 "--out", str(out), "--json"])
    assert result.exit_code == 0, result.output
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["channel_id"] == "newrpg" and form_adapter.validate_map(written)
    assert operator.visited == [str(store.get_channel("newrpg")["url"])]
    assert not hasattr(operator, "filled"), "drafting is read-only"


def test_cli_draft_refuses_unknown_and_prohibited_channels(monkeypatch, store):
    runner, app = _cli(monkeypatch, store, _FakeOperator())
    result = runner.invoke(app, ["draft-map", "no-such-channel", "--profile", "auto"])
    assert result.exit_code == 1
    prohibited = next(c for c in store.list_channels() if c.get("automation_policy") == "prohibited")
    result = runner.invoke(app, ["draft-map", prohibited["id"], "--profile", "auto"])
    assert result.exit_code == 1 and "prohibits" in result.output


def test_cli_adapters_still_lists_maps(monkeypatch, store, tmp_path):
    runner, app = _cli(monkeypatch, store, _FakeOperator())
    monkeypatch.setattr(form_adapter, "ADAPTER_DIR", tmp_path / "none")
    result = runner.invoke(app, ["adapters", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []
