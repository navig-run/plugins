"""SSRF route-guard for Playwright browser automation.

Validating only the *entry* URL is not enough for a real browser. Playwright follows
HTTP redirects, ``<meta refresh>`` and JS ``location=`` on its own, and loads whatever
subresources (images, scripts, ``fetch``/XHR) the page asks for — none of which passed
the entry check. So a public URL the agent was steered to (by a prompt-injection riding
model output, or a malicious page) that ``302``s to ``169.254.169.254`` (cloud metadata)
or the local daemon would be rendered and its content read back to the model.

This installs interceptors that re-validate in-page requests and WebSocket connections against the
SSRF policy and stop the blocked ones. **It is not sufficient alone.** Playwright calls a route
handler for the FIRST request of a redirect chain only, so a redirect to a denied host still
connects. Launch the browser with ``egress.EgressProxy`` as its proxy to close that;
this guard then remains a cheap early refusal. A browser that is already running cannot be given a
proxy: add ``install_browser_fetch_guard`` there, which sees every redirect hop.

Usage: Install it on a Playwright ``BrowserContext``
(covers every current and future tab/page) or a single ``Page``. Verdicts are cached per
host for the life of the target — DNS is blocking and pages hit the same hosts repeatedly.
Unverifiable ⇒ blocked (**fail closed**): a host we cannot resolve is one the browser could
not have safely reached anyway.

Secure by default; local/LAN hosts are reachable only when the operator sets
``net.ssrf.allow_private_network`` (via ``policy_from_config``), exactly like every other
navig SSRF surface (``safe_fetch``, ``ics_calendar``, ``browser_fetch``).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from navig_sdk.ssrf import SsrfPolicy, check_url

logger = logging.getLogger(__name__)

# Only http(s) leaves the machine through ``route()``. data:/blob:/about:/chrome:/file
# resources never make an outbound request, so they are not an SSRF vector and blocking
# them would break rendering for no security gain. ws(s):// is guarded separately via
# ``route_web_socket`` (``route()`` never sees it).
_NETWORK_SCHEMES = frozenset({"http", "https"})


def ssrf_verdict(url: str, policy: SsrfPolicy) -> bool:
    """Whether *policy* permits fetching *url* (synchronous — resolves DNS via ``check_url``).

    Non-network schemes (``data:``/``blob:``/``about:`` …) are always allowed. A blocked
    range OR an unresolvable host returns ``False`` (fail closed).
    """
    scheme = url.partition("://")[0].lower()
    if scheme not in _NETWORK_SCHEMES:
        return True
    try:
        check_url(url, policy)
        return True
    except Exception:  # noqa: BLE001 — SsrfBlockedError, ValueError, or DNS failure ⇒ blocked
        return False


async def install_ssrf_route_guard(target: Any, policy: SsrfPolicy) -> None:
    """Abort every request *target* makes that the SSRF *policy* rejects.

    *target* is a Playwright ``BrowserContext`` (preferred — covers all tabs) or ``Page``;
    both expose ``.route(pattern, handler)``. See the module docstring for the threat model.
    """
    verdicts: dict[str, bool] = {}

    async def _handler(route: Any) -> None:
        try:
            url = route.request.url
            scheme = url.partition("://")[0].lower()
            if scheme not in _NETWORK_SCHEMES:
                await route.continue_()  # data:/blob:/about: never leave the process
                return

            host_key = url.partition("://")[2].split("/", 1)[0].lower()
            allowed = verdicts.get(host_key)
            if allowed is None:
                allowed = await asyncio.to_thread(ssrf_verdict, url, policy)
                verdicts[host_key] = allowed
                if not allowed:
                    logger.warning("browser SSRF guard blocked in-page request to %s", host_key)

            await (route.continue_() if allowed else route.abort())
        except Exception as exc:  # noqa: BLE001 — a raising route handler can hang Playwright
            logger.debug("browser SSRF route guard handler error: %s", exc)

    await target.route("**/*", _handler)

    # ``route()`` never sees WebSocket connections — a page's ``new WebSocket("ws://127.0.0.1")``
    # would reach an internal service untouched. Validate each one as its http(s) twin.
    route_ws = getattr(target, "route_web_socket", None)
    if route_ws is None:  # Playwright < 1.48 has no WebSocket routing
        logger.warning("browser SSRF guard: WebSocket routing unavailable, ws:// is unguarded")
        return

    async def _ws_handler(ws: Any) -> None:
        try:
            url = ws.url
            scheme, sep, rest = url.partition("://")
            http_url = {"ws": "http", "wss": "https"}.get(scheme.lower(), scheme) + sep + rest
            host_key = rest.split("/", 1)[0].lower()
            allowed = verdicts.get(host_key)
            if allowed is None:
                allowed = await asyncio.to_thread(ssrf_verdict, http_url, policy)
                verdicts[host_key] = allowed
            if not allowed:
                logger.warning("browser SSRF guard blocked in-page WebSocket to %s", host_key)
                await ws.close()
                return
            ws.connect_to_server()
        except Exception as exc:  # noqa: BLE001 — a raising handler can hang Playwright
            logger.debug("browser SSRF WebSocket guard handler error: %s", exc)

    await route_ws("**/*", _ws_handler)


async def install_browser_fetch_guard(browser: Any, policy: SsrfPolicy) -> Any:
    """Refuse, in an ATTACHED Chromium, every http(s) request the *policy* rejects.

    Chromium's own ``Fetch`` interception pauses each redirect hop separately, which Playwright's
    ``route()`` does not report. It is enabled on the browser target, not on a page: measured, a
    page session misses cross-site frames and popups. It covers every tab of that browser until
    the connection closes, and does not cover WebSockets (``install_ssrf_route_guard`` does).

    Unlike the proxy it checks the name, not the connection, so a DNS answer that changes between
    the check and the connection is not caught. Raises if Chromium refuses the interception.
    """
    session = await browser.new_browser_cdp_session()
    verdicts: dict[str, bool] = {}
    tasks: set[asyncio.Task[None]] = set()

    async def _decide(event: dict[str, Any]) -> None:
        request_id, url = event["requestId"], event["request"]["url"]
        host_key = url.partition("://")[2].split("/", 1)[0].lower()
        try:
            if url.partition("://")[0].lower() not in _NETWORK_SCHEMES:
                allowed = True
            else:
                known = verdicts.get(host_key)
                allowed = await asyncio.to_thread(ssrf_verdict, url, policy) if (
                    known is None) else known
                verdicts[host_key] = allowed
            if allowed:
                await session.send("Fetch.continueRequest", {"requestId": request_id})
                return
            logger.warning("browser SSRF guard blocked a request to %s", host_key)
            await session.send(
                "Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"}
            )
        except Exception as exc:  # noqa: BLE001 — the tab or the connection closed meanwhile
            logger.debug("browser SSRF fetch guard: %s", type(exc).__name__)

    def _paused(event: dict[str, Any]) -> None:
        task = asyncio.ensure_future(_decide(event))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    session.on("Fetch.requestPaused", _paused)
    await session.send("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})
    return session
