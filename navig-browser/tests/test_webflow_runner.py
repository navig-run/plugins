"""WebflowRunner against the local fixture shop (apps/dock/extension/harness/webflow-fixture):
a recorded-shape flow replays to a verified outcome with no model, a renamed button is
reached through a fallback, a vanished one fails as not_found, a false assertion fails the
run, the origin pin holds, and no parameter value reaches the report."""

from __future__ import annotations

import asyncio
import functools
import http.server
import json
import threading
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
webflows = pytest.importorskip("navig.webflows")

from navig_browser.webflow_runner import WebflowRunner  # noqa: E402

FIXTURE = Path(__file__).resolve().parents[3] / "apps" / "dock" / "extension" / "harness" / "webflow-fixture"


@pytest.fixture(scope="module")
def site(browsable_server):
    handler = functools.partial(_Quiet, directory=str(FIXTURE))
    srv = browsable_server(handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def order_flow(origin: str, query: str = "") -> dict:
    raw = {
        "schema": webflows.SCHEMA,
        "name": "Fixture order",
        "origins": [origin],
        "start_url": f"{origin}/order.html{query}",
        "params": [{"name": "customer"}, {"name": "plan", "default": "pro"}, {"name": "password", "type": "secret"}],
        "steps": [
            {"action": "fill", "testid": "customer-name", "value": "{{customer}}", "fallbacks": [{"css": "#name"}]},
            {"action": "fill", "testid": "plan", "value": "{{plan}}"},
            {"action": "fill", "testid": "password", "value": "{{password}}", "sensitive": True},
            {"action": "click", "testid": "next", "fallbacks": [{"role": "button", "name": "Next"}],
             "expect": {"url_contains": "/confirm.html"}},
            {"action": "fill", "role": "checkbox", "name": "I agree to the terms", "value": True},
            {"action": "click", "role": "button", "name": "Place order", "expect": {"url_contains": "/done.html"}},
            {"action": "assert", "has_text": "Order confirmed for {{customer}} (pro) · account verified"},
        ],
    }
    v = webflows.validate_webflow(raw)
    assert v.ok, v.errors
    return v.doc


VALUES = {"customer": "Ada Lovelace", "plan": "pro", "password": "correct horse battery"}


async def _run(doc: dict, values: dict = VALUES, **kw):
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            seen = []
            report = await WebflowRunner(page).run(doc, values, on_step=seen.append, **kw)
            return report, seen
        finally:
            await browser.close()


def run(doc, values=VALUES, **kw):
    try:
        return asyncio.run(_run(doc, values, **kw))
    except Exception as exc:  # a missing Chromium build is an environment gap, not a pass
        if "Executable doesn't exist" in str(exc):
            pytest.skip("Playwright Chromium is not installed (playwright install chromium)")
        raise


def test_full_replay_is_verified(site: str) -> None:
    doc = order_flow(site)
    report, seen = run(doc)
    assert report.status == "verified", report.to_dict()
    assert [s.ok for s in report.steps] == [True] * len(doc["steps"])
    assert report.final_url.endswith("/done.html")
    assert [s.index for s in seen] == list(range(len(doc["steps"])))
    text = json.dumps(report.to_dict())
    assert "correct horse" not in text and "Ada" not in text


def test_a_flow_without_a_check_completes_but_is_not_verified(site: str) -> None:
    doc = order_flow(site)
    doc["steps"] = [s for s in doc["steps"] if s["action"] != "assert"]
    report, _ = run(doc)
    assert report.status == "completed", report.to_dict()


def test_a_renamed_button_is_reached_through_its_fallback(site: str) -> None:
    report, _ = run(order_flow(site, "?v=2"))
    assert report.status == "verified", report.to_dict()
    assert report.steps[3].locator == 1  # testid changed; role+name still matched


def test_a_vanished_button_fails_as_not_found(site: str) -> None:
    doc = order_flow(site, "?v=3")
    doc["steps"][3]["timeout_ms"] = 600
    report, _ = run(doc)
    assert report.status == "failed"
    failed = report.failed
    assert failed.index == 3 and failed.category == "not_found"
    assert len(report.steps) == 4  # stopped at the first failure


def test_a_false_assertion_fails_the_run(site: str) -> None:
    doc = order_flow(site)
    doc["steps"][-1] = {"id": "s7", "action": "assert", "has_text": "Order confirmed for Grace", "timeout_ms": 800}
    report, _ = run(doc)
    assert report.status == "failed" and report.failed.category == "assertion"


def test_leaving_the_origins_stops_the_run(site: str) -> None:
    doc = order_flow(site)
    doc["origins"] = ["http://127.0.0.1:1"]  # a document tampered with after validation
    report, _ = run(doc)
    assert report.status == "failed" and report.steps[0].category == "origin"


def test_secret_values_are_scrubbed_from_errors(site: str) -> None:
    doc = order_flow(site)
    doc["steps"][2]["css"] = doc["steps"][2].pop("testid") + "-gone"
    doc["steps"][2]["timeout_ms"] = 300
    report, _ = run(doc)
    assert report.failed.category == "not_found"
    assert VALUES["password"] not in json.dumps(report.to_dict())


def test_a_vault_secret_is_asked_for_on_its_page_and_a_refusal_fails_closed(site: str) -> None:
    from navig_browser.webflow_runner import StepFailed, WebflowRunner

    doc = order_flow(site)
    secret = next(p for p in doc["params"] if p["type"] == "secret")
    secret["vault"] = {"domain": "127.0.0.1", "username": "ada"}
    values = {k: v for k, v in VALUES.items() if k != secret["name"]}
    asked: list[tuple[str, str]] = []

    async def provide(param: str, page_url: str) -> str:
        asked.append((param, page_url))
        return "vault-pw-123"

    async def refuse(param: str, page_url: str) -> str:
        raise StepFailed("denied", "not for this page")

    async def go(provider):
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch()
            page = await browser.new_page()
            try:
                report = await WebflowRunner(page).run(doc, values, vault_params={secret["name"]}, secret_provider=provider)
                return report, await page.evaluate("JSON.parse(sessionStorage.getItem('order') || '{}').pwLen || 0")
            finally:
                await browser.close()

    try:
        ok, pw_len = asyncio.run(go(provide))
    except Exception as exc:  # a missing Chromium build is an environment gap, not a pass
        if "Executable doesn't exist" in str(exc):
            pytest.skip("Playwright Chromium is not installed (playwright install chromium)")
        raise
    assert ok.status == "verified", ok.to_dict()
    assert pw_len == len("vault-pw-123")
    assert asked == [(secret["name"], f"{site}/order.html")]
    bad, pw_len = asyncio.run(go(refuse))
    assert bad.status == "failed" and bad.failed.category == "denied"
    assert pw_len == 0, "nothing was submitted"



def test_repair_reaches_a_fully_renamed_button_and_reports_the_evidence(site: str) -> None:
    # ?v=3 renames the Next button's testid, id AND text: no recorded locator survives,
    # so the run fails without repair — and with repair=True it proves its own fix.
    broken = order_flow(site, "?v=3")
    plain, _ = run(broken)
    assert plain.status == "failed" and plain.failed.category == "not_found"

    report, _ = run(order_flow(site, "?v=3"), repair=True)
    assert report.status == "verified", report.to_dict()
    assert len(report.repairs) == 1, report.repairs
    ev = report.repairs[0]
    assert ev["index"] == 3 and ev["action"] == "click"
    assert ev["from"].get("testid") == "next" and ev["to"] == {"testid": "next-step"}
    assert "next-step" in ev["why"]
    assert report.steps[3].ok and report.steps[3].repaired is not None
    # the repair changed a locator and nothing else: origins and the start page stand.
    assert report.repairs[0]["to"].keys() <= {"role", "name", "testid", "css", "has_text", "xpath", "nth"}


def test_a_check_is_never_repaired(site: str) -> None:
    # A failing assertion must stay failing: repairing it would certify a page that
    # no longer shows the outcome. (category is assertion, so repair is not even asked.)
    doc = order_flow(site, "?v=3")
    doc["steps"][-1]["has_text"] = "Payment was declined"
    report, _ = run(doc, repair=True, max_repairs=5)
    # The click before it was legitimately repaired; the CHECK then failed as recorded.
    assert report.status == "failed" and report.steps[-1].category == "assertion"
    assert report.steps[-1].repaired is None, "a failing check must never be repaired"
    assert [r["index"] for r in report.repairs] == [3], report.repairs


def test_start_index_continues_after_a_checkpoint(site: str) -> None:
    doc = order_flow(site)
    doc["steps"] = [s for s in doc["steps"] if s["action"] != "assert"]  # sessionStorage dies with a browser
    report, _ = run(doc, start_index=4, start_url=f"{site}/confirm.html")
    assert report.status == "completed", report.to_dict()
    assert report.start_index == 4
    # The completed prefix is emitted as proven-skipped verdicts; 4 and 5 execute.
    assert [s.index for s in report.steps] == [0, 1, 2, 3, 4, 5]
    assert [s.category for s in report.steps[:4]] == ["skipped"] * 4
    assert [s.ok for s in report.steps[4:]] == [True, True]
