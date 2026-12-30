"""crawl + API-discovery engine — hermetic. Mocks httpx + the SSRF check_url so
no real DNS or network happens; proves BFS/same-origin/depth limits, robots.txt
honouring, SSRF refusal of the start URL, and OpenAPI candidate probing + parse."""

from __future__ import annotations

import asyncio
import json

import pytest

from navig_devnet import crawl as cr


class _FakeResp:
    def __init__(self, status=200, content_type="text/html", body="", url="http://x/"):
        self.status_code = status
        self.headers = {"content-type": content_type}
        self._body = body
        self.url = url

    @property
    def text(self):
        return self._body


class _FakeClient:
    """Async-context httpx stand-in. ``routes`` maps a URL to a _FakeResp (or a
    callable). An unknown URL returns 404."""

    def __init__(self, routes):
        self.routes = routes
        self.requested = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def request(self, method, url, headers=None, content=None, timeout=None):
        self.requested.append(url)
        r = self.routes.get(url)
        if r is None:
            return _FakeResp(status=404, body="", url=url)
        if callable(r):
            return r(url)
        location = r.headers.get("location")
        if self.follow_redirects and location:  # what real httpx does, unchecked
            return await self.request(method, location, headers, content, timeout)
        return r

    follow_redirects = False


def _install(monkeypatch, routes, *, record_checks=None):
    import httpx

    if record_checks is None:
        monkeypatch.setattr(cr, "check_url", lambda url, policy=None: None)
    else:
        monkeypatch.setattr(cr, "check_url", lambda url, policy=None: record_checks.append(url))
    client = _FakeClient(routes)

    def _make(**k):
        client.follow_redirects = bool(k.get("follow_redirects"))
        return client

    monkeypatch.setattr(httpx, "AsyncClient", _make)
    # make httpx.Timeout harmless
    monkeypatch.setattr(httpx, "Timeout", lambda t: t)
    return client


def _html(title, hrefs):
    links = "".join(f'<a href="{h}">x</a>' for h in hrefs)
    return f"<html><head><title>{title}</title></head><body>{links}</body></html>"


# ── crawl ──────────────────────────────────────────────────────────────────
def test_crawl_follows_same_origin_links_bfs(monkeypatch):
    routes = {
        "http://site.example/robots.txt": _FakeResp(status=404),
        "http://site.example/": _FakeResp(body=_html("Home", ["/a", "/b", "http://other.example/x"]),
                                          url="http://site.example/"),
        "http://site.example/a": _FakeResp(body=_html("A", []), url="http://site.example/a"),
        "http://site.example/b": _FakeResp(body=_html("B", []), url="http://site.example/b"),
    }
    _install(monkeypatch, routes)
    out = cr.crawl_sync("http://site.example/", max_pages=25, max_depth=2)
    urls = {p["url"] for p in out["pages"]}
    assert urls == {"http://site.example/", "http://site.example/a", "http://site.example/b"}
    # off-origin link was discovered but NOT crawled (same_origin default)
    assert "http://other.example/x" not in urls
    home = next(p for p in out["pages"] if p["url"] == "http://site.example/")
    assert home["title"] == "Home"
    assert out["count"] == 3


def test_crawl_respects_max_pages(monkeypatch):
    routes = {"http://site.example/robots.txt": _FakeResp(status=404),
              "http://site.example/": _FakeResp(body=_html("Home", ["/a", "/b", "/c"]),
                                                 url="http://site.example/")}
    for p in ("a", "b", "c"):
        routes[f"http://site.example/{p}"] = _FakeResp(body=_html(p, []), url=f"http://site.example/{p}")
    _install(monkeypatch, routes)
    out = cr.crawl_sync("http://site.example/", max_pages=2, max_depth=3)
    assert out["count"] == 2
    assert out["truncated"] is True


def test_crawl_depth_limit_stops_recursion(monkeypatch):
    routes = {
        "http://site.example/robots.txt": _FakeResp(status=404),
        "http://site.example/": _FakeResp(body=_html("Home", ["/a"]), url="http://site.example/"),
        "http://site.example/a": _FakeResp(body=_html("A", ["/b"]), url="http://site.example/a"),
        "http://site.example/b": _FakeResp(body=_html("B", []), url="http://site.example/b"),
    }
    _install(monkeypatch, routes)
    out = cr.crawl_sync("http://site.example/", max_depth=1)
    urls = {p["url"] for p in out["pages"]}
    # depth 0 = home, depth 1 = /a; /b is depth 2 and must not be fetched
    assert urls == {"http://site.example/", "http://site.example/a"}


def test_crawl_honours_robots_disallow(monkeypatch):
    robots = "User-agent: *\nDisallow: /private\n"
    routes = {
        "http://site.example/robots.txt": _FakeResp(content_type="text/plain", body=robots),
        "http://site.example/": _FakeResp(body=_html("Home", ["/private", "/ok"]),
                                           url="http://site.example/"),
        "http://site.example/ok": _FakeResp(body=_html("OK", []), url="http://site.example/ok"),
        "http://site.example/private": _FakeResp(body=_html("secret", []), url="http://site.example/private"),
    }
    client = _install(monkeypatch, routes)
    out = cr.crawl_sync("http://site.example/")
    priv = next(p for p in out["pages"] if p["url"].endswith("/private"))
    assert priv["status"] == 0 and "robots" in priv["error"]
    # the disallowed URL was never actually fetched
    assert "http://site.example/private" not in client.requested
    assert out["robots_respected"] is True


def test_crawl_ignore_robots_fetches_everything(monkeypatch):
    robots = "User-agent: *\nDisallow: /private\n"
    routes = {
        "http://site.example/robots.txt": _FakeResp(content_type="text/plain", body=robots),
        "http://site.example/": _FakeResp(body=_html("Home", ["/private"]), url="http://site.example/"),
        "http://site.example/private": _FakeResp(body=_html("secret", []), url="http://site.example/private"),
    }
    client = _install(monkeypatch, routes)
    out = cr.crawl_sync("http://site.example/", respect_robots=False)
    assert "http://site.example/private" in client.requested
    assert out["robots_respected"] is False


def test_crawl_blocked_start_raises_before_io(monkeypatch):
    from navig_sdk.ssrf import SsrfBlockedError

    def boom(url, policy=None):
        raise SsrfBlockedError("blocked", url)

    monkeypatch.setattr(cr, "check_url", boom)
    with pytest.raises(SsrfBlockedError):
        cr.crawl_sync("http://169.254.169.254/")


def test_crawl_bad_start_url_raises():
    with pytest.raises(cr.CrawlError):
        cr.crawl_sync("not a url at all /// :::")


def test_crawl_per_page_error_does_not_abort(monkeypatch):
    def transport_error(url):
        raise RuntimeError("connection reset")

    routes = {
        "http://site.example/robots.txt": _FakeResp(status=404),
        "http://site.example/": _FakeResp(body=_html("Home", ["/a", "/b"]), url="http://site.example/"),
        "http://site.example/a": transport_error,
        "http://site.example/b": _FakeResp(body=_html("B", []), url="http://site.example/b"),
    }
    _install(monkeypatch, routes)
    out = cr.crawl_sync("http://site.example/")
    bad = next(p for p in out["pages"] if p["url"].endswith("/a"))
    assert bad["status"] == 0 and "connection reset" in bad["error"]
    # the crawl continued to /b despite /a failing
    assert any(p["url"].endswith("/b") and p["status"] == 200 for p in out["pages"])


# ── discover_api ──────────────────────────────────────────────────────────
_SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "Pet API", "version": "1.2.3"},
    "servers": [{"url": "https://api.pets.example/v1"}],
    "paths": {
        "/pets": {
            "get": {"summary": "List pets", "operationId": "listPets"},
            "post": {"summary": "Create a pet"},
        },
        "/pets/{id}": {"get": {"description": "Get one pet"}},
    },
}


def test_discover_api_finds_spec_at_candidate(monkeypatch):
    routes = {
        "http://api.example/openapi.json": _FakeResp(
            content_type="application/json", body=json.dumps(_SPEC),
            url="http://api.example/openapi.json"),
    }
    _install(monkeypatch, routes)
    out = cr.discover_api_sync("http://api.example")
    assert out["title"] == "Pet API"
    assert out["version"] == "1.2.3"
    assert out["endpoint_count"] == 3
    methods = {(e["method"], e["path"]) for e in out["endpoints"]}
    assert ("GET", "/pets") in methods and ("POST", "/pets") in methods
    assert ("GET", "/pets/{id}") in methods
    # summary falls back to description
    one = next(e for e in out["endpoints"] if e["path"] == "/pets/{id}")
    assert one["summary"] == "Get one pet"


def test_discover_api_direct_spec_url(monkeypatch):
    routes = {
        "http://api.example/custom/spec.json": _FakeResp(
            content_type="application/json", body=json.dumps(_SPEC),
            url="http://api.example/custom/spec.json"),
    }
    client = _install(monkeypatch, routes)
    out = cr.discover_api_sync("http://api.example/custom/spec.json")
    assert out["endpoint_count"] == 3
    # the given URL was tried FIRST (before the well-known candidates)
    assert client.requested[0] == "http://api.example/custom/spec.json"


def test_discover_api_skips_non_openapi_json(monkeypatch):
    # /openapi.json returns valid JSON that is NOT an OpenAPI doc → keep probing
    routes = {
        "http://api.example/openapi.json": _FakeResp(
            content_type="application/json", body=json.dumps({"hello": "world"}),
            url="http://api.example/openapi.json"),
        "http://api.example/swagger.json": _FakeResp(
            content_type="application/json", body=json.dumps(_SPEC),
            url="http://api.example/swagger.json"),
    }
    _install(monkeypatch, routes)
    out = cr.discover_api_sync("http://api.example")
    assert out["spec_url"] == "http://api.example/swagger.json"
    assert out["endpoint_count"] == 3


def test_discover_api_not_found_raises(monkeypatch):
    _install(monkeypatch, {})  # every candidate 404s
    with pytest.raises(cr.CrawlError, match="no OpenAPI"):
        cr.discover_api_sync("http://api.example")


def test_discover_api_swagger_2_host(monkeypatch):
    spec2 = {"swagger": "2.0", "host": "api.old.example",
             "info": {"title": "Legacy"}, "paths": {"/x": {"get": {"summary": "x"}}}}
    routes = {
        "http://api.example/openapi.json": _FakeResp(
            content_type="application/json", body=json.dumps(spec2),
            url="http://api.example/openapi.json"),
    }
    _install(monkeypatch, routes)
    out = cr.discover_api_sync("http://api.example")
    assert out["openapi"] == "2.0"
    assert out["servers"] == ["api.old.example"]


def test_discover_api_blocked_target_raises(monkeypatch):
    from navig_sdk.ssrf import SsrfBlockedError

    def boom(url, policy=None):
        raise SsrfBlockedError("blocked", url)

    monkeypatch.setattr(cr, "check_url", boom)
    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: _FakeClient({}))
    monkeypatch.setattr(httpx, "Timeout", lambda t: t)
    # every candidate is blocked → recorded as tried-with-error, then not-found
    with pytest.raises(cr.CrawlError, match="no OpenAPI"):
        cr.discover_api_sync("http://10.0.0.1")


# ── redirects: every hop is SSRF-checked before it is requested ───────────
_METADATA = "http://169.254.169.254/latest/meta-data/"


def _redirect(to):
    r = _FakeResp(status=302, body="")
    r.headers = {"content-type": "text/html", "location": to}
    return r


def _block_metadata(monkeypatch):
    from navig_sdk.ssrf import SsrfBlockedError

    def check(url, policy=None):
        if "169.254.169.254" in url:
            raise SsrfBlockedError("blocked", url)

    monkeypatch.setattr(cr, "check_url", check)


def test_crawl_redirect_to_metadata_is_blocked_not_followed(monkeypatch):
    routes = {
        "http://site.example/robots.txt": _redirect(_METADATA),
        "http://site.example/": _redirect(_METADATA),
    }
    client = _install(monkeypatch, routes)
    _block_metadata(monkeypatch)
    out = cr.crawl_sync("http://site.example/")
    page = out["pages"][0]
    assert page["status"] == 0 and "SsrfBlockedError" in page["error"]
    assert not any("169.254.169.254" in u for u in client.requested)


def test_crawl_follows_a_public_redirect(monkeypatch):
    routes = {
        "http://site.example/robots.txt": _FakeResp(status=404),
        "http://site.example/": _redirect("/home"),
        "http://site.example/home": _FakeResp(body=_html("Home", []), url="http://site.example/home"),
    }
    seen = []
    _install(monkeypatch, routes, record_checks=seen)
    out = cr.crawl_sync("http://site.example/", max_depth=0)
    assert out["pages"][0]["status"] == 200 and out["pages"][0]["title"] == "Home"
    assert "http://site.example/home" in seen  # the hop was validated


def test_discover_api_redirect_to_metadata_is_blocked(monkeypatch):
    routes = {"http://api.example/openapi.json": _redirect(_METADATA)}
    client = _install(monkeypatch, routes)
    _block_metadata(monkeypatch)
    with pytest.raises(cr.CrawlError):
        cr.discover_api_sync("http://api.example/")
    assert "http://api.example/openapi.json" in client.requested
    assert not any("169.254.169.254" in u for u in client.requested)


# ── origin authority: scheme-aware default ports, bracketed IPv6 ──────────
@pytest.mark.parametrize(("url", "origin"), [
    ("http://h.example/x", "http://h.example"),
    ("https://h.example:443/x", "https://h.example"),
    ("http://h.example:443/x", "http://h.example:443"),
    ("https://h.example:80/x", "https://h.example:80"),
    ("http://[::1]:8080/x", "http://[::1]:8080"),
    ("https://[2001:db8::1]/", "https://[2001:db8::1]"),
])
def test_origin_url_keeps_the_authority(url, origin):
    assert cr._origin_url(url) == origin


def test_robots_fetched_from_a_non_default_port(monkeypatch):
    client = _install(monkeypatch, {
        "http://site.example:443/": _FakeResp(body=_html("Home", []), url="http://site.example:443/"),
    })
    cr.crawl_sync("http://site.example:443/")
    assert client.requested[0] == "http://site.example:443/robots.txt"


def test_discover_api_probes_a_bracketed_ipv6_origin(monkeypatch):
    client = _install(monkeypatch, {})
    with pytest.raises(cr.CrawlError):
        cr.discover_api_sync("http://[::1]:8080/", allow_private=True)
    assert client.requested[0] == "http://[::1]:8080/openapi.json"


# ── scheme-less input: a bare host means http:// ───────────────────────────
def test_crawl_accepts_a_bare_host(monkeypatch):
    client = _install(monkeypatch, {
        "http://example.com/": _FakeResp(body=_html("Home", []), url="http://example.com/"),
    })
    out = cr.crawl_sync("example.com", respect_robots=False)
    assert out["start"] == "http://example.com"
    assert client.requested == ["http://example.com"]


def test_discover_api_accepts_a_bare_host(monkeypatch):
    client = _install(monkeypatch, {})
    with pytest.raises(cr.CrawlError, match="no OpenAPI"):
        cr.discover_api_sync("example.com")
    assert client.requested[0] == "http://example.com/openapi.json"


# ── off-origin crawl: each origin's own robots.txt ─────────────────────────
def test_off_origin_crawl_applies_each_origins_robots(monkeypatch):
    routes = {
        "http://a.example/robots.txt": _FakeResp(content_type="text/plain",
                                                 body="User-agent: *\nDisallow: /open\n"),
        "http://b.example/robots.txt": _FakeResp(content_type="text/plain",
                                                 body="User-agent: *\nDisallow: /x\n"),
        "http://a.example/": _FakeResp(
            body=_html("A", ["http://b.example/x", "http://b.example/open"]),
            url="http://a.example/"),
        "http://b.example/x": _FakeResp(body=_html("X", []), url="http://b.example/x"),
        "http://b.example/open": _FakeResp(body=_html("O", []), url="http://b.example/open"),
    }
    client = _install(monkeypatch, routes)
    out = cr.crawl_sync("http://a.example/", same_origin=False)
    by_url = {p["url"]: p for p in out["pages"]}
    # B's own rule blocks /x ...
    assert "robots" in by_url["http://b.example/x"]["error"]
    assert "http://b.example/x" not in client.requested
    # ... and A's "Disallow: /open" is not applied to B
    assert by_url["http://b.example/open"]["status"] == 200
    assert "http://b.example/robots.txt" in client.requested


# ── discovery: unreachable target is not "no spec" ─────────────────────────
def test_discover_api_unreachable_target_is_distinct(monkeypatch):
    def refused(url):
        raise ConnectionError("connection refused")

    routes = {"http://api.example" + c: refused for c in cr.OPENAPI_CANDIDATES}
    _install(monkeypatch, routes)
    with pytest.raises(cr.CrawlUnreachableError, match="could not reach"):
        cr.discover_api_sync("http://api.example")


def test_discover_api_all_404_is_not_unreachable(monkeypatch):
    _install(monkeypatch, {})
    with pytest.raises(cr.CrawlError) as info:
        cr.discover_api_sync("http://api.example")
    assert not isinstance(info.value, cr.CrawlUnreachableError)


# ── overall time budget ──────────────────────────────────────────────────────


def _slow_client(monkeypatch, routes, slow):
    """`_install`, with the URLs in *slow* never answering."""
    client = _install(monkeypatch, routes)
    answer = client.request

    async def request(method, url, headers=None, content=None, timeout=None):
        if url in slow:
            await asyncio.sleep(60)
        return await answer(method, url, headers, content, timeout)

    monkeypatch.setattr(client, "request", request)


def test_crawl_out_of_budget_returns_the_pages_it_has(monkeypatch):
    """REGRESSION: a slow site made the whole OS request time out with nothing to show."""
    _slow_client(
        monkeypatch,
        {"http://site/": _FakeResp(body=_html("Home", ["http://site/a", "http://site/b"]), url="http://site/")},
        slow={"http://site/a"},
    )
    out = asyncio.run(cr.crawl("http://site/", respect_robots=False, budget=0.3))
    assert out["truncated"] is True
    assert out["pages"][0]["title"] == "Home"
    assert "http://site/b" not in [p["url"] for p in out["pages"]]


def test_crawl_cut_off_on_its_last_page_is_still_truncated(monkeypatch):
    _slow_client(monkeypatch, {"http://site/": _FakeResp(body=_html("Home", ["http://site/a"]), url="http://site/")},
                 slow={"http://site/a"})
    out = asyncio.run(cr.crawl("http://site/", respect_robots=False, budget=0.3))
    assert out["truncated"] is True


def test_crawl_budget_covers_robots(monkeypatch):
    _slow_client(monkeypatch, {}, slow={"http://site/robots.txt"})
    with pytest.raises(cr.CrawlUnreachableError):
        asyncio.run(cr.crawl("http://site/", budget=0.2))


def test_discover_api_out_of_budget_is_not_no_spec(monkeypatch):
    """Running out of time is an unknown answer, never "this site has no spec"."""
    _slow_client(monkeypatch, {}, slow={"http://site" + cr.OPENAPI_CANDIDATES[1]})
    with pytest.raises(cr.CrawlUnreachableError, match="too slow"):
        asyncio.run(cr.discover_api("http://site/", budget=0.3))


def test_the_deck_routes_answer_inside_the_os_proxy_limit():
    from navig_devnet.deck_routes import devnet as routes

    assert 0 < routes.ROUTE_BUDGET_SECONDS < 15
