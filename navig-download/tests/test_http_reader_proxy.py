"""The SSR reader leaves through the proxy the caller asked for.

`read_post_http` / `_get_html` and the share-link probe `_final_url` took no
proxy, so `tiktok info <photo> --proxy X` and `info()`'s yt-dlp-refused fallback
both made a direct request from the host IP despite the requested route.
"""
from __future__ import annotations

from typer.testing import CliRunner

from navig_download.commands.download import tiktok_app
from navig_download.tiktok import engine

_PROXY = "http://p:1"
_SHORT = "https://vm.tiktok.com/ZZZproxy/"
_PHOTO = "https://www.tiktok.com/@u/photo/42"


def _record(monkeypatch):
    seen: dict[str, list] = {"html": [], "final": []}

    def _html(url, **kw):
        seen["html"].append(kw.get("proxy"))
        return ""

    def _final(url, **kw):
        seen["final"].append(kw.get("proxy"))
        return _PHOTO

    monkeypatch.setattr(engine, "_get_html", _html)
    monkeypatch.setattr(engine, "_final_url", _final)
    engine._resolved.clear()
    engine._info_cache.clear()
    return seen


def test_info_fallback_reads_through_the_requested_proxy(monkeypatch):
    seen = _record(monkeypatch)
    ydl_proxy = []

    def _boom(**kw):
        ydl_proxy.append(kw.get("proxy"))
        raise RuntimeError("ERROR: [TikTok] 42: Unexpected response from webpage request")

    monkeypatch.setattr(engine, "_ydl", _boom)
    try:
        engine.info(_SHORT, proxy=_PROXY)
    except Exception:  # noqa: BLE001 — the blob is empty; only the route matters here
        pass
    assert ydl_proxy == [_PROXY]
    assert seen["html"] and all(p == _PROXY for p in seen["html"])
    assert seen["final"] and all(p == _PROXY for p in seen["final"])


def test_cli_photo_fast_path_honours_proxy(monkeypatch):
    seen = _record(monkeypatch)
    monkeypatch.setattr("navig_download.commands.download._browser_post",
                        lambda *a, **kw: {"meta": {}})
    CliRunner().invoke(tiktok_app, ["info", _SHORT, "--proxy", _PROXY])
    assert seen["final"] and all(p == _PROXY for p in seen["final"])
    assert seen["html"] and all(p == _PROXY for p in seen["html"])
