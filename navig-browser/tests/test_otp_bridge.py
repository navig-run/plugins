"""The last metre: type the code, read it back, submit, and notice the page moved on.

Runs the real JS in a real (headless) Chromium, the same way the login-wall test does.
The read-back is the point: a widget that silently rewrites input must be reported,
never submitted — a wrong fill burns one of the service's attempts.
"""

from __future__ import annotations

import importlib

import pytest

from navig_browser.otp_bridge import fill_code

pytestmark = pytest.mark.timeout(90)

_BOXES = "<form id='f'>" + "".join("<input maxlength='1' />" for _ in range(6)) + \
         "<button type='submit'>SE CONNECTER</button></form>"
_SUBMIT_REMOVES = """
<script>
document.getElementById('f').addEventListener('submit', (e) => {
  e.preventDefault();
  window.__submitted = (window.__submitted || 0) + 1;
  document.querySelectorAll('input').forEach((i) => i.remove());
});
</script>
"""
_SINGLE = """
<form id='f'>
  <input id='otp' name='otp' autocomplete='one-time-code' inputmode='numeric' />
  <button type='submit'>SE CONNECTER</button>
</form>
<script>
document.getElementById('f').addEventListener('submit', (e) => {
  e.preventDefault();
  window.__submitted = (window.__submitted || 0) + 1;
  document.querySelectorAll('input').forEach((i) => i.remove());
});
</script>
"""
_REWRITES = """
<form id='g'>
  <input id='otp' name='otp' autocomplete='one-time-code' />
  <button type='submit'>Verify</button>
</form>
<script>
document.getElementById('g').addEventListener('submit', (e) => {
  e.preventDefault();
  window.__submitted = (window.__submitted || 0) + 1;
});
document.getElementById('otp').addEventListener('input', (e) => {
  e.target.value = e.target.value.slice(0, 3);  // a field that silently truncates
});
</script>
"""


class _PageController:
    """The slice of BrowserController the bridge uses — real Playwright page underneath."""

    def __init__(self, page) -> None:
        self._page = page

    async def get_url(self) -> str:
        return self._page.url

    async def wait_for_stable(self) -> None:
        await self._page.wait_for_timeout(50)


async def _load(page, body: str) -> None:
    await page.set_content(f"<!doctype html><html><body>{body}</body></html>")
    await page.wait_for_timeout(30)


def _browser_available() -> bool:
    return importlib.util.find_spec("playwright") is not None


@pytest.mark.asyncio
async def test_split_boxes_are_filled_read_back_and_submitted() -> None:
    if not _browser_available():
        pytest.skip("playwright not installed")
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await _load(page, _BOXES + _SUBMIT_REMOVES)
        result = await fill_code(_PageController(page), "483920")
        submitted = await page.evaluate("() => window.__submitted || 0")
        await browser.close()
    assert result.found and result.filled
    assert result.verified
    assert result.fields == 6
    assert result.submitted
    assert submitted == 1
    assert result.success
    assert result.moved_on


@pytest.mark.asyncio
async def test_single_input_is_filled_and_submitted() -> None:
    if not _browser_available():
        pytest.skip("playwright not installed")
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await _load(page, _SINGLE)
        result = await fill_code(_PageController(page), "483920")
        submitted = await page.evaluate("() => window.__submitted || 0")
        await browser.close()
    assert result.verified and result.fields == 1
    assert submitted == 1


@pytest.mark.asyncio
async def test_a_rewriting_field_is_reported_and_never_submitted() -> None:
    if not _browser_available():
        pytest.skip("playwright not installed")
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await _load(page, _REWRITES)
        result = await fill_code(_PageController(page), "483920")
        submitted = await page.evaluate("() => window.__submitted || 0")
        await browser.close()
    assert result.filled is True
    assert result.verified is False
    assert result.error
    assert submitted == 0
    assert result.success is False


@pytest.mark.asyncio
async def test_a_page_without_an_otp_field_reports_not_found() -> None:
    if not _browser_available():
        pytest.skip("playwright not installed")
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await _load(page, "<h1>Welcome</h1>")
        result = await fill_code(_PageController(page), "483920")
        await browser.close()
    assert result.found is False
    assert result.success is False
    assert "no one-time-code field" in result.error


class _FlowPage:
    def __init__(self, url: str) -> None:
        self.url = url

    async def get_url(self) -> str:
        return self.url


class _Registry:
    def __init__(self, *, submit: bool = True) -> None:
        from types import SimpleNamespace

        self._flow = SimpleNamespace(target_domain="o2switch.fr", status="ready",
                                     submit=submit, decision="present")
        self.taken = 0
        self.outcomes: list[str] = []

    def flow(self, flow_id: str):
        return self._flow

    def take_code(self, flow_id: str):
        from types import SimpleNamespace

        self.taken += 1
        return SimpleNamespace(value="483920", masked="**3920")

    def mark_used(self, flow_id: str, **kw) -> None:
        pass

    def record_outcome(self, flow_id: str, status: str, **kw) -> None:
        self.outcomes.append(status)


@pytest.mark.asyncio
async def test_a_code_is_never_typed_into_another_domain() -> None:
    from navig_browser.otp_bridge import fill_for_flow

    registry = _Registry()
    page = _FlowPage("https://o2switch.fr.evil.test/login")
    result = await fill_for_flow(page, registry, "f1")
    assert not result.success and "not the flow's target" in result.error
    assert registry.taken == 0  # the code was neither read nor consumed


@pytest.mark.asyncio
async def test_the_gate_decides_submission_unless_the_operator_does(monkeypatch) -> None:
    from navig_browser import otp_bridge

    asked: list[bool] = []

    async def fake_fill(controller, code, *, submit=True, settle_ms=400):
        asked.append(submit)
        return otp_bridge.FillResult(found=True, filled=True, verified=True)

    monkeypatch.setattr(otp_bridge, "fill_code", fake_fill)
    registry = _Registry(submit=False)
    page = _FlowPage("https://login.o2switch.fr/code")
    result = await otp_bridge.fill_for_flow(page, registry, "f1")
    assert result.success and registry.outcomes == ["ready"]  # entered, not "failed"
    await otp_bridge.fill_for_flow(page, registry, "f1", submit=True)
    assert asked == [False, True]


@pytest.mark.asyncio
async def test_a_still_visible_code_field_is_not_a_finished_login() -> None:
    if not _browser_available():
        pytest.skip("playwright not installed")
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await _load(page, "<form onsubmit='return false'><input name='code'>"
                          "<button type='submit'>Verify</button></form>")
        result = await fill_code(_PageController(page), "483920", settle_ms=0)
        await browser.close()
    assert not result.moved_on and not result.success
