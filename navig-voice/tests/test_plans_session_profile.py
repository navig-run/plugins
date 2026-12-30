"""Plans (two-phase), session memory and the durable profile."""

from __future__ import annotations

import pytest

from navig_voice import paths
from navig_voice.plans import (
    Action,
    ActionPlan,
    PlanError,
    PlanStore,
    Proposal,
)
from navig_voice.profile import ProfileStore
from navig_voice.session import SessionState
from navig_voice.store import StateError


def _proposal(destructive: bool = False) -> Proposal:
    return Proposal(
        skill="home",
        intent="home.power",
        language="en",
        speech="Turning off the Desk lamp.",
        display_text="Desk lamp: off",
        actions=[Action("power", {"device": "desk-lamp", "action": "off"}, target="desk-lamp")],
        destructive=destructive,
        data={"device": {"id": "desk-lamp", "name": "Desk lamp"}},
    )


def test_proposal_roundtrip():
    proposal = _proposal()
    restored = Proposal.from_dict(proposal.as_dict())
    assert restored == proposal


def test_plan_store_persists_and_claims_once(tmp_path):
    store = PlanStore(path=tmp_path / "plans.json", clock=lambda: 1000.0)
    plan = store.create(_proposal())
    assert plan.token.startswith("plan-")
    assert store.get(plan.token).proposal == _proposal()
    claimed, fresh = store.claim(plan.token)
    assert fresh is True
    assert claimed.proposal.intent == "home.power"
    store.finish(plan.token, {"ok": True, "speech": "done"})
    replay, fresh_again = store.claim(plan.token)
    assert fresh_again is False
    assert replay.result == {"ok": True, "speech": "done"}


def test_plan_is_readable_from_another_store_instance(tmp_path):
    path = tmp_path / "plans.json"
    plan = PlanStore(path=path, clock=lambda: 1000.0).create(_proposal())
    reopened = PlanStore(path=path, clock=lambda: 1000.0)
    assert reopened.get(plan.token) is not None


def test_plan_expires(tmp_path):
    now = [1000.0]
    store = PlanStore(path=tmp_path / "plans.json", ttl=60.0, clock=lambda: now[0])
    plan = store.create(_proposal())
    now[0] = 1100.0
    assert store.get(plan.token) is None
    with pytest.raises(PlanError):
        store.claim(plan.token)


def test_plan_unknown_token_raises(tmp_path):
    store = PlanStore(path=tmp_path / "plans.json", clock=lambda: 1000.0)
    with pytest.raises(PlanError):
        store.claim("plan-nope")


def test_plan_file_is_written_under_the_config_dir(state_dir):
    PlanStore(clock=lambda: 1000.0).create(_proposal())
    assert paths.plans_path().exists()


def test_plan_pending_lists_only_live_plans(tmp_path):
    store = PlanStore(path=tmp_path / "plans.json", clock=lambda: 1000.0)
    store.create(_proposal())
    store.create(_proposal())
    assert len(store.pending()) == 2


def test_action_plan_serialization():
    plan = ActionPlan(
        token="plan-abc",
        created_at=1.0,
        expires_at=2.0,
        proposal=_proposal(),
        result={"ok": True},
    )
    assert ActionPlan.from_dict(plan.as_dict()).token == "plan-abc"


# ── session ──────────────────────────────────────────────────────────────


def test_session_pending_slot_lifecycle():
    session = SessionState()
    assert session.waiting is False
    session.set_pending(intent="home.power", slot="device", slots={"action": "off"},
                        language="en", skill="home")
    assert session.waiting is True
    session.clear_pending()
    assert session.waiting is False


def test_session_reference_resolution():
    session = SessionState()
    assert session.resolve_reference("it") == "it"
    session.record("home.power", "home", device="desk lamp")
    assert session.resolve_reference("it") == "desk lamp"
    assert session.resolve_reference("that") == "desk lamp"
    assert session.resolve_reference("clim") == "clim"


def test_session_as_dict_is_small_json():
    session = SessionState()
    session.record("status", "status")
    payload = session.as_dict()
    assert payload["turns"] == 1
    assert payload["last_intent"] == "status"


# ── profile ──────────────────────────────────────────────────────────────


def test_profile_roundtrip(state_dir):
    store = ProfileStore()
    profile = store.set_name("Alex")
    assert profile.name == "Alex"
    assert ProfileStore().load().name == "Alex"
    assert paths.profile_path().exists()


def test_profile_requires_a_name(state_dir):
    with pytest.raises(ValueError):
        ProfileStore().set_name("   ")


def test_profile_missing_file_is_empty(state_dir):
    assert ProfileStore().load().name == ""


def test_profile_corrupt_file_raises_and_is_not_overwritten(state_dir):
    paths.ensure_dir()
    paths.profile_path().write_text("{broken", encoding="utf-8")
    with pytest.raises(StateError):
        ProfileStore().load()
    assert paths.profile_path().read_text(encoding="utf-8") == "{broken"


def test_profile_clear(state_dir):
    store = ProfileStore()
    store.set_name("Alex")
    store.clear()
    assert store.load().name == ""
