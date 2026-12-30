"""The delegation engine end to end, with the app faked.

These are the promises the CLI and the MCP tools both stand on: the right thread is reused, the
model is verified before a prompt is typed, a failure leaves the registry intact, and the
returned payload carries both the new contract and the old one.
"""

from __future__ import annotations

import pytest

from navig_perplexity import engine
from navig_perplexity.engine import DelegationError, Request, delegate
from navig_perplexity.threads import Registry

from fake_driver import FakeDriver

THREAD_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    FakeDriver.instances = []
    FakeDriver.fail_at = None
    FakeDriver.reported_model = None
    FakeDriver.answer_text = "the finished work"
    FakeDriver.sources = ["https://example.com/source"]
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(engine, "Driver", FakeDriver)
    return tmp_path


def run(prompt: str, reg: Registry, **kwargs) -> dict:
    kwargs.setdefault("project", "navig")
    request = Request(prompt=prompt, **kwargs)
    return delegate(request, registry=reg).as_dict()


def registry() -> Registry:
    return Registry()


# ── the happy path ───────────────────────────────────────────────────────


def test_a_new_delegation_creates_a_thread_and_returns_the_work():
    result = run("write an article about spatial browsers", registry())
    assert result["success"] is True
    assert result["status"] == "completed"
    assert result["content"] == "the finished work"
    assert result["task_type"] == "article"
    assert result["thread_id"] == THREAD_ID
    assert result["thread_alias"]
    thread = registry().get(result["thread_alias"])
    assert thread.remote_id == THREAD_ID
    assert thread.turns == 1
    assert thread.model == result["model_used"]


def test_the_old_contract_is_still_present():
    result = run("research the state of local-first sync", registry())
    for key in ("ok", "answer", "sources", "model", "thread", "chars", "question"):
        assert key in result, key
    assert result["ok"] is True
    assert result["answer"] == result["content"]
    assert result["thread"] == result["thread_id"]


def test_the_cdp_payload_names_its_backend():
    """The CHANGELOG promises `backend` says which transport answered; the CDP
    path used to omit the key while the API path set it — so a caller could
    not tell a desktop answer from an API one by reading the payload."""
    result = run("write an article about spatial browsers", registry())
    assert result["backend"] == "cdp"


def test_the_model_is_verified_before_anything_is_typed():
    run("compare three architectures", registry())
    names = FakeDriver.instances[-1].call_names()
    assert names.index("verify_target") < names.index("ask")


def test_the_routed_model_is_the_one_set_in_the_app():
    result = run("write an article", registry())
    driver = FakeDriver.instances[-1]
    assert driver.find("set_model") == ("set_model", result["model_used"])
    assert result["reasoning_used"] in ("on", "off")


# ── conversations ────────────────────────────────────────────────────────


def test_continue_sends_the_next_message_to_the_same_thread():
    reg = registry()
    first = run("write an article", reg)
    second = run("make the intro shorter", reg, thread=first["thread_alias"])
    assert second["thread_alias"] == first["thread_alias"]
    assert second["thread_id"] == THREAD_ID
    driver = FakeDriver.instances[-1]
    assert driver.find("goto_thread") == ("goto_thread", THREAD_ID)
    # Both turns were recorded against the one conversation.
    assert reg.get(first["thread_alias"]).turns == 2


def test_a_topic_is_reused_within_the_project():
    reg = registry()
    first = run("give me 20 names for the app", reg, topic="anchor-branding")
    second = run("improve option seven", reg, topic="anchor-branding")
    assert second["thread_alias"] == first["thread_alias"]
    assert FakeDriver.instances[-1].find("goto_thread") is not None


def test_new_forces_a_fresh_thread_even_with_the_same_topic():
    reg = registry()
    first = run("give me names", reg, topic="anchor-branding")
    second = run("give me names again", reg, topic="anchor-branding", new=True)
    assert second["thread_alias"] != first["thread_alias"]


def test_a_thread_from_another_project_is_not_reused_by_accident():
    reg = registry()
    run("write an article", reg, project="navig", topic="shared")
    other = Request(prompt="continue it", project="schema", topic="shared")
    assert delegate(other, registry=reg).as_dict()["thread_alias"] != "shared"


def test_continuing_another_projects_thread_needs_the_explicit_flag():
    reg = registry()
    first = run("write an article", reg, project="navig")
    with pytest.raises(DelegationError) as excinfo:
        delegate(
            Request(prompt="continue", project="schema", thread=first["thread_alias"]),
            registry=reg,
        )
    assert "--cross-project" in str(excinfo.value.hint)
    allowed = delegate(
        Request(prompt="continue", project="schema", thread=first["thread_alias"], cross_project=True),
        registry=reg,
    )
    assert allowed.as_dict()["success"] is True


def test_an_unknown_thread_alias_is_an_error_with_candidates():
    run("write", registry())
    with pytest.raises(DelegationError) as excinfo:
        delegate(Request(prompt="x", thread="nope"), registry=registry())
    assert excinfo.value.candidates


# ── failure behaviour ────────────────────────────────────────────────────


def test_a_failed_turn_leaves_the_thread_intact():
    reg = registry()
    first = run("write an article", reg)
    FakeDriver.fail_at = "ask"
    with pytest.raises(DelegationError):
        run("make it shorter", reg, thread=first["thread_alias"])
    thread = reg.get(first["thread_alias"])
    assert thread.remote_id == THREAD_ID
    assert thread.turns == 1  # unchanged by the failure


def test_a_model_that_does_not_stick_is_reported_not_hidden():
    FakeDriver.reported_model = "Best"
    result = run("write an article", registry())
    assert result["model_used"] == "Best"
    assert any("requested" in note for note in result["notes"])


def test_a_failed_model_switch_fails_the_delegation():
    FakeDriver.fail_at = "set_model"
    with pytest.raises(DelegationError) as excinfo:
        run("write", registry())
    assert "not selectable" in str(excinfo.value)


def test_computer_mode_refuses_an_explicit_model():
    with pytest.raises(DelegationError) as excinfo:
        run("do the task", registry(), mode="computer", model="Grok 4.7")
    assert "Computer" in str(excinfo.value)


def test_computer_mode_reports_no_model_because_there_is_no_picker():
    result = run("run the task", registry(), mode="computer")
    assert result["mode"] == "computer"
    assert any("computer mode" in note.lower() for note in result["notes"])


# ── files ────────────────────────────────────────────────────────────────


def test_out_writes_the_content_and_refuses_to_clobber(tmp_path):
    target = tmp_path / "article.md"
    result = run("write an article", registry(), out=str(target))
    assert result["output_path"] == str(target)
    assert target.read_text(encoding="utf-8") == "the finished work"
    with pytest.raises(DelegationError) as excinfo:
        run("write again", registry(), out=str(target))
    assert "already exists" in str(excinfo.value)
    run("write again", registry(), out=str(target), force=True)


def test_full_writes_a_document_with_prompt_and_sources(tmp_path):
    target = tmp_path / "doc.md"
    run("write an article", registry(), out=str(target), full=True)
    text = target.read_text(encoding="utf-8")
    assert "# article" in text
    assert "## Prompt" in text
    assert "https://example.com/source" in text


# ── the composer lease ───────────────────────────────────────────────────


def test_a_second_agent_cannot_take_the_composer(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    path, owner = engine._composer_lease(1.0)
    try:
        with pytest.raises(DelegationError) as excinfo:
            engine._composer_lease(0.2)
        assert "composer" in str(excinfo.value)
    finally:
        engine._release(path, owner)
    path2, owner2 = engine._composer_lease(1.0)
    engine._release(path2, owner2)


def test_a_stale_composer_lease_is_reaped(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    path, owner = engine._composer_lease(1.0)
    engine._release(path, owner)
    path.write_text("dead-agent", encoding="utf-8")
    import os
    import time

    old = time.time() - engine.COMPOSER_TTL_S - 5
    os.utime(path, (old, old))
    path2, owner2 = engine._composer_lease(1.0)
    engine._release(path2, owner2)



def test_an_image_only_answer_counts_as_success_and_carries_its_images():
    """Prompt-triggered generation answers with a PNG and no prose — that is a result."""
    from navig_perplexity.engine import _payload
    from navig_perplexity import tasks as tasks_mod

    decision = tasks_mod.route("Generate an image of a red panda", task="marketing",
                               models=registry_caps())
    thread = registry().create(alias="img", project="navig", lifecycle="persistent",
                               title="Generate an image", backend="cdp")
    payload = _payload(
        request=Request(prompt="Generate an image", project="navig"),
        decision=decision,
        answer={"ok": True, "answer": "", "sources": [],
                "images": ["https://user-gen-media-assets.s3.amazonaws.com/x/generated.png"]},
        thread=thread,
        project="navig",
        project_path="",
        observed_model="Claude Sonnet 5.5",
        observed_thread="",
        notes=[],
        elapsed=1.0,
    )
    assert payload["success"] is True
    assert payload["status"] == "completed"
    assert payload["content"] == ""
    assert payload["images"][0].endswith("generated.png")


def registry_caps():
    from navig_perplexity import registry as registry_mod

    return registry_mod.build([{"label": "Claude Sonnet 5.5"}, {"label": "Kimi K3 Thinking"},
                               {"label": "Gemini 3.8 Flash"}, {"label": "Best"}])
