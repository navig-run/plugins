"""Against the REAL app — opt in with ``NAVIG_PERPLEXITY_LIVE=1``.

Two kinds of check:

* **read-only** (default): window, model capabilities, mode, routing against the live menu —
  no question is sent, so the suite leaves nothing behind;
* **write** (``NAVIG_PERPLEXITY_LIVE=1 NAVIG_PERPLEXITY_LIVE_WRITE=1``): one delegation and one
  follow-up in the *same* conversation, then archived. The prompt asks for one word, so the
  operator's history stays small and the thread is labelled ``navig-selftest-…``.
"""

from __future__ import annotations

import os
import time

import pytest

from navig_perplexity import app as appmod

LIVE = os.environ.get("NAVIG_PERPLEXITY_LIVE") == "1"
WRITE = os.environ.get("NAVIG_PERPLEXITY_LIVE_WRITE") == "1"

pytestmark = pytest.mark.skipif(
    not LIVE, reason="set NAVIG_PERPLEXITY_LIVE=1 to drive the installed desktop app"
)


@pytest.fixture(scope="module")
def driver():
    from navig_perplexity.driver import Driver

    if appmod.find_port() is None:
        pytest.skip("the Perplexity app is not attachable over CDP right now")
    with Driver(timeout=60) as active:
        yield active


# ── read-only ────────────────────────────────────────────────────────────


def test_the_window_is_usable(driver):
    status = driver.status()
    assert status["ok"] is True
    assert status["url"].startswith("http://perplexity.localhost")
    assert status["model"]


def test_the_model_menu_listed_by_the_live_account_carries_capabilities(driver):
    listing = driver.models()
    assert listing["models"], "the picker listed no selectable model"
    assert listing["current"], "no model was marked as current"
    caps = {c["label"]: c for c in listing["capabilities"]}
    assert caps, "no capabilities were inferred"
    assert any(c["thinking"] for c in caps.values()), "the account offers no thinking model"
    assert any(c["gated"] for c in caps.values()) is bool(listing["gated"])


def test_the_composer_mode_is_readable(driver):
    assert driver.mode() in ("search", "computer")


def test_routing_produces_a_decision_from_the_live_menu(driver):
    from navig_perplexity import registry, tasks

    listing = driver.models()
    caps = registry.build([*listing["models"], *({"label": g, "gated": True} for g in listing["gated"])])
    decision = tasks.route("compare three architectures for a desktop app", models=caps)
    assert decision.model.label in {m["label"] for m in listing["models"]}
    assert decision.reasoning == "on"


def test_a_follow_up_knows_which_question_it_follows(driver):
    snap = driver.snapshot()
    assert snap["answers"] <= snap["questions"]


# ── the write path (opt in a second time) ────────────────────────────────


@pytest.fixture(scope="module")
def delegated():
    """One delegation + one follow-up in the same conversation, archived at the end."""
    if not WRITE:
        pytest.skip("set NAVIG_PERPLEXITY_LIVE_WRITE=1 to send real prompts")
    from navig_perplexity.engine import Request, delegate

    topic = f"navig-selftest-{int(time.time())}"
    first = delegate(
        Request(
            prompt="Reply with exactly one word: alpha",
            task="rewrite",
            topic=topic,
            project="navig-live-test",
            timeout=120,
        )
    ).as_dict()
    second = delegate(
        Request(
            prompt="Now reply with exactly one word: beta",
            thread=first["thread_alias"],
            project="navig-live-test",
            timeout=120,
        )
    ).as_dict()
    yield first, second, topic
    try:
        from navig_perplexity.threads import Registry

        Registry().archive(first["thread_alias"])
    except Exception:  # noqa: BLE001 - cleanup must never fail the suite
        pass


def test_a_live_delegation_returns_content_and_a_thread(delegated):
    first, _, _ = delegated
    assert first["success"] is True
    assert first["content"].strip()
    assert first["thread_id"], "the app reported no thread id"
    assert first["thread_alias"].startswith("navig-selftest-")


def test_a_live_follow_up_lands_in_the_same_thread(delegated):
    first, second, _ = delegated
    assert second["success"] is True
    assert second["thread_id"] == first["thread_id"]
    assert second["thread_alias"] == first["thread_alias"]


def test_the_live_result_reports_the_model_it_actually_used(delegated):
    first, _, _ = delegated
    assert first["model_used"], "the app reported no model"
    assert first["reasoning_used"] in ("on", "off")
    assert first["reasoning_via"] == "model"


def test_a_live_conversation_can_be_deleted_from_the_app():
    """The one cleanup promise that needs the real app: delete, then confirm it is gone."""
    import time

    from navig_perplexity.driver import Driver
    from navig_perplexity.engine import Request, delegate, forget
    from navig_perplexity.threads import Registry

    topic = f"navig-cleanup-{int(time.time())}"
    prompt = "Reply with exactly one word: cleanup"
    result = delegate(
        Request(prompt=prompt, task="rewrite", topic=topic, project="navig-live-cleanup",
                timeout=120)
    ).as_dict()
    with Driver(timeout=60) as driver:
        titles = [row["title"] for row in driver.sidebar_rows()]
    assert any(title.startswith(prompt[:40]) for title in titles), titles[:6]

    out = forget([Registry().get(result["thread_alias"])])
    assert out["success"] is True
    with Driver(timeout=60) as driver:
        titles = [row["title"] for row in driver.sidebar_rows()]
    assert not any(title.startswith(prompt[:40]) for title in titles), "the conversation is still listed"
