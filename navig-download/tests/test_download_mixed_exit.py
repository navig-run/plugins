"""`_download_mixed` must not report a total photo failure as a green success.

`download_photos` returns ``ok=False`` with per-post failure entries (and no
top-level ``error``) when every post fails, or when the browser tier is missing
after the HTTP pre-read. Only the ``error and not posts`` shape used to exit 1;
these shapes printed ``Photos: 0/N`` in green and exited 0.
"""
from __future__ import annotations

import pytest
import typer

from navig_download.commands import download as dl
from navig_download.tiktok import engine

_PHOTO = "https://www.tiktok.com/@u/photo/1"
_VIDEO = "https://www.tiktok.com/@u/video/2"


def _run(urls, monkeypatch, pres, *, is_photo=None):
    monkeypatch.setattr(engine, "is_photo_post", is_photo or (lambda u: "/photo/" in u))
    monkeypatch.setattr(engine, "download_photos", lambda *a, **kw: pres)
    calls: list[list[str]] = []

    def _videos(urls, **kw):
        calls.append(list(urls))
        return {"count": len(urls), "output_dir": "out"}

    monkeypatch.setattr(engine, "download_urls", _videos)
    monkeypatch.setattr(dl, "_resolve_session", lambda login, **kw: None)
    dl._download_mixed(urls, out="out", watermark=False, workers=1, skip_existing=False,
                       metadata=False, delay=0, throttle="", no_rate_limit=False)
    return calls


@pytest.mark.parametrize("pres", [
    # single photo post that failed (download_photos' one-URL branch)
    {"ok": False, "posts": [{"url": _PHOTO, "ok": False, "error": "x"}], "count": 0,
     "images": 0},
    # browser unavailable after the HTTP pre-read: failed entries AND an error
    {"ok": False, "posts": [{"url": _PHOTO, "ok": False, "error": "no browser"}],
     "count": 0, "images": 0, "error": "no browser"},
])
def test_every_photo_post_failing_exits_1(monkeypatch, pres):
    with pytest.raises(typer.Exit) as exc:
        _run([_PHOTO], monkeypatch, pres)
    assert exc.value.exit_code == 1


def test_a_successful_photo_post_still_exits_cleanly(monkeypatch):
    pres = {"ok": True, "posts": [{"url": _PHOTO, "ok": True, "count": 2, "total": 2,
                                   "output_dir": "out"}], "count": 1, "images": 2}
    _run([_PHOTO], monkeypatch, pres)


def test_each_url_is_classified_once(monkeypatch):
    """A share link whose first resolution fails and second succeeds used to land
    in neither list; classified once, it goes down exactly one path."""
    answers = iter([False, True])
    seen: list[str] = []

    def _flaky(u):
        seen.append(u)
        return next(answers)

    pres = {"ok": True, "posts": [], "count": 1, "images": 1}
    calls = _run(["https://vm.tiktok.com/ZZZ/"], monkeypatch, pres, is_photo=_flaky)
    assert len(seen) == 1
    assert calls == [["https://vm.tiktok.com/ZZZ/"]]


def test_a_failed_video_is_not_reported_as_a_non_http_arg(monkeypatch, capsys):
    """`download_urls` returns `count` = landed and `attempted` = tried. Reading
    `count` as the attempted number blamed one failure among two valid URLs on a
    "not http(s)" argument and printed "attempted 1"."""
    monkeypatch.setattr(engine, "is_photo_post", lambda u: False)
    monkeypatch.setattr(engine, "download_urls",
                        lambda urls, **kw: {"count": 1, "attempted": 2, "output_dir": "out"})
    dl._download_mixed([_VIDEO, _VIDEO + "3"], out="out", watermark=False, workers=1,
                       skip_existing=False, metadata=False, delay=0, throttle="",
                       no_rate_limit=False)
    out = capsys.readouterr().out
    assert "not http(s)" not in out
    assert "1/2 downloaded" in out
