"""propose(): the bounded repair rules, pure — no browser, no model.



The page's site changed (renamed test id, renamed button, renumbered ids): the rules must

offer a provable identity drift first, a structural fallback only after it, nothing at all

when no identity survives — and never a locator key that could move the run (url/value).

"""



from __future__ import annotations



from pathlib import Path



import pytest



from navig_browser.webflow_repair import MAX_PROPOSALS, REPAIRABLE, propose





def el(**kw):

    base = {"role": "", "name": "", "testid": "", "id": "", "text": "", "nth": 1}

    base.update(kw)

    return base





def test_a_renamed_name_is_offered_as_role_plus_the_new_name():

    step = {"action": "click", "role": "button", "name": "Renew plan"}

    elements = [el(role="button", name="Renew plan now"), el(role="button", name="Cancel")]

    got = propose(step, elements)

    assert got[0].locator == {"role": "button", "name": "Renew plan now"}

    assert "Renew plan" in got[0].why and "Renew plan now" in got[0].why





def test_an_equal_name_is_offered_only_when_extra_keys_broke_the_match():

    # The name still matches — but the recorded nth no longer does (count changed).

    # Re-proposing the whole recorded locator would be dead weight; dropping nth is the repair.

    step = {"action": "click", "role": "button", "name": "Next", "nth": 3}

    elements = [el(role="button", name="Next")]

    got = propose(step, elements)

    assert got[0].locator == {"role": "button", "name": "Next"}

    assert "same words" in got[0].why

    # With nothing extra recorded, the still-matching locator is proposed back nowhere

    # (equality is skipped) — and with no structural guess left, nothing is proposed.

    assert propose({"action": "click", "role": "button", "name": "Next"},

                   [el(role="button", name="Next")]) == []





def test_a_renamed_test_id_is_matched_by_a_shared_token():

    step = {"action": "click", "testid": "next"}

    elements = [el(role="button", name="Continue", testid="next-step", id="go-on")]

    got = propose(step, elements)

    assert got[0].locator == {"testid": "next-step"}

    assert "next-step" in got[0].why





def test_an_id_behind_a_css_locator_is_offered_when_the_new_id_recognises_it():

    step = {"action": "click", "css": "#next"}

    elements = [el(role="button", id="next-btn")]

    assert propose(step, elements)[0].locator == {"css": "#next-btn"}





def test_a_completely_unrecognisable_id_gets_no_css_guess():

    step = {"action": "click", "css": "#next"}

    elements = [el(role="button", id="go-on")]

    assert not [p for p in propose(step, elements) if p.locator.get("css")]





def test_a_never_matching_name_gets_no_structural_guess():

    # The recorded name does not exist in any form and no nth was recorded: the lone

    # button on the page is NOT proposed — repair stays fail-closed instead of clicking

    # whatever unrelated control happens to be unique.

    step = {"action": "click", "role": "button", "name": "A button that never existed"}

    elements = [el(role="button", name="Continue"), el(role="textbox", name="Full name")]

    assert propose(step, elements) == []

    # Even with extra recorded identity that is equally gone, nothing is invented.

    step = {"action": "click", "role": "button", "name": "Next", "testid": "next", "css": "#next"}

    assert propose(step, elements) == []





def test_the_recorded_locator_that_still_exists_needs_no_repair():

    # propose() is only ever asked after a failed match; if the identity still stands

    # (e.g. it failed on position alone), equality is skipped and no guess replaces it.

    assert propose({"action": "click", "role": "button", "name": "Next"},

                   [el(role="button", name="Next")]) == []





def test_a_position_is_used_when_the_role_and_count_still_hold():

    step = {"action": "click", "role": "button", "name": "Delete", "nth": 2}

    elements = [el(role="button", name="Edit", nth=1), el(role="button", name="Remove", nth=2)]

    got = propose(step, elements)

    assert any(p.locator == {"role": "button", "nth": 2} for p in got)





def test_text_only_steps_get_nothing_when_the_text_is_gone():

    step = {"action": "assert", "has_text": "Order confirmed"}

    assert propose(step, [el(role="status", text="No order found")]) == []





def test_every_proposal_stays_inside_the_repairable_keys():

    step = {"action": "click", "role": "button", "name": "Next", "testid": "next", "css": "#next", "nth": 1}

    elements = [el(role="button", name="Next now", testid="next-step", id="next-btn", nth=1),

                el(role="link", name="Next", nth=1)]

    got = propose(step, elements)
    assert len(got) >= 1, "this drift must yield at least one proposal (anti-vacuity)"
    for p in got:
        assert set(p.locator) <= set(REPAIRABLE), p.locator
        assert "url" not in p.locator and "value" not in p.locator




def test_the_proposal_list_is_capped():

    step = {"action": "click", "role": "button", "name": "Next"}

    elements = [el(role="button", name=f"Next {i}") for i in range(12)]

    assert len(propose(step, elements)) <= MAX_PROPOSALS





def test_proposals_are_pairwise_distinct():

    # Two identity branches can describe the same element; the list must never offer

    # the same locator twice (the runner would try it once anyway, but evidence would lie).

    step = {"action": "click", "role": "button", "name": "Next", "testid": "next", "css": "#next", "nth": 2}

    elements = [el(role="button", name="Next now", testid="next-step", id="next-btn", nth=1),

                el(role="button", name="Next thing", testid="next-btn", id="next", nth=2)]

    got = propose(step, elements)

    locs = [p.locator for p in got]

    assert len(locs) == len(set(map(lambda d: tuple(sorted(d.items())), locs)))





@pytest.mark.parametrize("step,elements", [

    ({"action": "click"}, [el(role="button")]),                       # nothing to repair by

    ({"action": "click", "role": "button", "name": "Next"}, []),      # empty page

])

def test_no_identity_no_proposal(step, elements):

    assert propose(step, elements) == []





# ── against the real fixture (needs a browser) ──────────────────────────────────



def _skip_or_chromium(exc: BaseException) -> bool:

    return "Executable doesn't exist" in str(exc)





async def _repair_on(page, step):

    from navig_browser.webflow_repair import repair

    from navig_browser.webflow_runner import WebflowRunner



    return await repair(page, step, WebflowRunner(page)._match)





@pytest.mark.asyncio

async def test_a_fully_renamed_button_is_repaired_by_the_shared_matcher(page_factory):

    # order.html?v=3 renames the Next button's testid (next→next-step), id (next→go-on)

    # and its text (Next→Continue): the recorded step matches nothing.

    page, site = await page_factory("order.html?v=3")

    step = {"action": "click", "role": "button", "name": "Next", "testid": "next", "css": "#next",

            "fallbacks": [{"role": "button", "name": "Next"}], "expect": {"url_contains": "/confirm.html"}}

    got = await _repair_on(page, step)

    assert got is not None, "the renamed button must be reachable"

    repaired, proposal = got

    # Identity drift (the test id's shared token) beats the structural fallback.

    assert repaired["testid"] == "next-step"

    assert "next-step" in proposal.why

    # The repair never touches behaviour — only the locator, and the stale fallbacks go.

    assert repaired["action"] == "click" and repaired["expect"] == step["expect"]

    assert "url" not in repaired and "fallbacks" not in repaired

    assert set(repaired) <= {"id", "action", "testid", "role", "name", "css", "nth", "expect", "timeout_ms", "sensitive", "note", "fallbacks"}





@pytest.mark.asyncio

async def test_nothing_repairable_fails_closed(page_factory):

    page, site = await page_factory("order.html")

    step = {"action": "click", "role": "button", "name": "A button that never existed"}

    assert await _repair_on(page, step) is None





@pytest.fixture

def page_factory(browsable_server):

    """(page, site) for a fixture URL — skips when no Chromium is installed."""

    pytest.importorskip("playwright.async_api")

    FIXTURE = Path(__file__).resolve().parents[3] / "apps" / "dock" / "extension" / "harness" / "webflow-fixture"



    import functools

    import http.server

    import threading

    from playwright.async_api import async_playwright



    class _Quiet(http.server.SimpleHTTPRequestHandler):

        def log_message(self, *a):

            pass



    srv = browsable_server(functools.partial(_Quiet, directory=str(FIXTURE)))

    threading.Thread(target=srv.serve_forever, daemon=True).start()

    site = f"http://127.0.0.1:{srv.server_address[1]}"



    pages = []



    async def make(rel: str):

        p = await async_playwright().start()

        try:

            browser = await p.chromium.launch()

            page = await browser.new_page()

        except Exception as exc:  # noqa: BLE001 — environment gap, not a pass

            await p.stop()

            srv.shutdown()

            if _skip_or_chromium(exc):

                pytest.skip("Playwright Chromium is not installed (playwright install chromium)")

            raise

        pages.append((p, browser))

        await page.goto(f"{site}/{rel}")

        return page, site



    yield make

    for p, browser in pages:

        try:

            browser.close()

            p.stop()

        except Exception:  # noqa: BLE001

            pass

    srv.shutdown()



# ── §9: challenge detection (classification only — never evasion) ──────────────

async def _label(page_factory, html: str):
    from navig_browser.webflow_repair import detect_challenge

    page, _site = await page_factory("order.html")
    await page.set_content(html)
    return await detect_challenge(page)


@pytest.mark.asyncio
async def test_detect_challenge_classifies_each_marker_and_the_clean_page(page_factory):
    clean = "<html><head><title>Shop</title></head><body><h1>New order</h1></body></html>"
    assert await _label(page_factory, clean) is None

    recaptcha = ("<html><head><title>Shop</title></head><body>"
                 "<div class=\"g-recaptcha\" data-sitekey=\"k\"></div></body></html>")
    assert await _label(page_factory, recaptcha) == "CAPTCHA"

    iframe = ('<html><head><title>Shop</title></head><body>'
              '<iframe src="https://challenges.cloudflare.com/turnstile/v0/api.js"></iframe></body></html>')
    assert await _label(page_factory, iframe) == "CAPTCHA"

    otp = ('<html><head><title>Two-factor</title></head><body>'
           '<input autocomplete="one-time-code" name="otp" /></body></html>')
    assert await _label(page_factory, otp) == "MFA code prompt"

    verify = ('<html><head><title>Just a moment</title></head><body>'
              "<p>Verify you are human to continue</p></body></html>")
    assert await _label(page_factory, verify) == "human verification"
