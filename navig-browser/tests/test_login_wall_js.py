"""The login-wall JS must tell a logged-out page from a logged-in one — by CTA too.

Live regression (2026-10-14): `navig vault login capture github.com` reported
`verified: true` on the LOGGED-OUT homepage — no password field, no `/login` in
the URL, so `pwd || otp` alone was vacuously "signed in". A junk session was
saved as verified, and every later restore would have claimed success on a
logged-out page. The wall now also counts an exact-text sign-in CTA.

Runs the real JS in a real (headless) Chromium, the same way `test_lenses_run_in_a_real_page`
does; skips when playwright/chromium is absent.
"""

from __future__ import annotations

import asyncio
import importlib.util

import pytest

from navig_browser.autofill import _LOGIN_WALL_JS  # noqa: PLC0415

# One browser start serves every case, and it may try three browsers at 30 s each. A cap below
# that sum kills the whole pytest process on a busy machine instead of reaching the skip.
_LAUNCH_MS = 30_000
pytestmark = pytest.mark.timeout(120)

_PAGE = """
<!doctype html><html><body>{body}</body></html>
"""

CASES = [
    # (name, body, expect_wall)
    ("password field is a wall",
     "<input type='password'>", True),
    ("otp field is a wall",
     "<input autocomplete='one-time-code'>", True),
    ("clean page reads as signed in",
     "<nav><a href='/settings'>Settings</a></nav>", False),
    # THE regression: logged-out homepage with a header Sign in link.
    ("header Sign in link is a wall",
     "<nav><a href='/login'>Sign in</a></nav>", True),
    ("Sign in button (no href) is a wall",
     "<button>Sign in</button>", True),
    ("log-in spelling is a wall",
     "<a href='/users/sign_in'>Log in</a>", True),
    # Guards against marketing false positives.
    ("exact text to a non-auth path is not a wall",
     "<a href='/pricing'>Sign in</a>", False),
    ("long marketing copy is not a wall",
     "<a href='/login'>Sign in to our newsletter</a>", False),
]


@pytest.fixture(scope="module")
def walls() -> dict[str, bool]:
    """The wall verdict for every case, read in one browser (a fresh page each)."""
    if importlib.util.find_spec("playwright") is None:
        pytest.skip("playwright not installed")

    from playwright.async_api import async_playwright

    async def read_all() -> dict[str, bool] | None:
        async with async_playwright() as pw:
            browser = None
            for channel in (None, "chrome", "msedge"):
                try:
                    browser = await pw.chromium.launch(
                        headless=True, channel=channel, timeout=_LAUNCH_MS
                    )
                    break
                except Exception:  # noqa: BLE001 — that binary isn't here
                    continue
            if browser is None:
                return None
            try:
                verdicts = {}
                for name, body, _expect in CASES:
                    page = await browser.new_page()
                    await page.set_content(_PAGE.format(body=body))
                    verdicts[name] = bool(await page.evaluate(_LOGIN_WALL_JS))
                    await page.close()
                return verdicts
            finally:
                await browser.close()

    verdicts = asyncio.run(read_all())
    if verdicts is None:
        pytest.skip("no chromium available")
    return verdicts


@pytest.mark.parametrize("name, body, expect", CASES, ids=[c[0] for c in CASES])
def test_login_wall_js(walls: dict[str, bool], name: str, body: str, expect: bool) -> None:
    assert walls[name] is expect, f"{name}: wall check misclassified"
