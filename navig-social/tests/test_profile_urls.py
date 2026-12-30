"""The browser path must open the platform's real profile page."""
from __future__ import annotations

import pytest

from navig_social import stats


@pytest.mark.parametrize(
    ("platform", "handle", "url"),
    [
        ("tiktok", "@user", "https://www.tiktok.com/@user"),
        ("tiktok", "user", "https://www.tiktok.com/@user"),
        ("linkedin", "jane-doe", "https://www.linkedin.com/in/jane-doe/"),
        ("linkedin", "company/acme", "https://www.linkedin.com/company/acme/"),
        ("youtube", "@chan", "https://www.youtube.com/@chan"),
        ("youtube", "UC" + "a" * 22, "https://www.youtube.com/channel/UC" + "a" * 22),
        ("vk", "club1", "https://vk.com/club1"),
        ("x", "@user", "https://x.com/user"),
    ],
)
def test_a_handle_without_a_url_opens_the_profile(monkeypatch, platform, handle, url):
    opened = []

    def _fetch(p, target, h, **kwargs):
        opened.append(target)
        return stats.StatResult(platform=p, handle=h, status="ok")

    monkeypatch.setattr(stats, "fetch_via_cdp", _fetch)
    for resolver, _ in stats.API_FETCHERS.values():
        monkeypatch.setattr(stats, resolver, lambda: None)

    stats.crawl_account({"platform": platform, "handle": handle})

    assert opened == [url]
