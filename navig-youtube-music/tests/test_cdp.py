"""The CDP transport: target ranking, identity, no-Origin attach, and safe teardown."""

from __future__ import annotations

import json

import pytest

from navig_youtube_music import app as appmod
from navig_youtube_music import cdp
from navig_youtube_music.errors import MusicError


def target(url="https://music.youtube.com/watch?v=a", title="YouTube Music", type_="page"):
    return cdp.CDPTarget(
        id="t1", type=type_, title=title, url=url,
        ws_url="ws://127.0.0.1:9331/devtools/page/t1",
    )


def test_music_page_wins_over_electron_shell_windows():
    pages = [
        target("file:///app/out/renderer/index.html#/youtube/toolbar", "Youtube Music"),
        target("about:blank", ""),
        target("https://music.youtube.com/", "YouTube Music"),
        target("file:///app/out/renderer/index.html#/api-integrations/authentication",
               "YouTube Music - Settings"),
    ]
    ranked = cdp.rank_targets(pages)
    assert ranked[0].url.startswith("https://music.youtube.com")
    assert all(page.url != "about:blank" for page in ranked)


def test_aux_windows_are_judged_by_url():
    assert cdp.is_aux_page("file:///app/index.html#/youtube/toolbar") is True
    assert cdp.is_aux_page("file:///app/index.html#/api-integrations/authentication") is True
    assert cdp.is_aux_page("https://music.youtube.com/watch?v=a") is False


def test_page_rank_orders_watch_before_search_before_home():
    watch = cdp.page_rank("https://music.youtube.com/watch?v=a", "")
    search = cdp.page_rank("https://music.youtube.com/search?q=x", "")
    home = cdp.page_rank("https://music.youtube.com/", "")
    assert watch < search <= home


def test_best_target_is_none_when_only_shell_windows_exist():
    assert cdp.best_target([target("about:blank", "")]) is None


# ── attach ──────────────────────────────────────────────────────────────────


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed = False
        self._responses: list[dict] = []

    def send(self, raw: str) -> None:
        message = json.loads(raw)
        self.sent.append(message)
        if message["method"] == "Runtime.enable":
            self._responses.append({"id": message["id"], "result": {}})
        elif message["method"] == "Runtime.evaluate":
            expression = message["params"]["expression"]
            value = {"title": "x"} if "document.title" in expression else True
            self._responses.append(
                {"id": message["id"], "result": {"result": {"value": value}}}
            )

    def recv(self, timeout=None):
        if self._responses:
            return json.dumps(self._responses.pop(0))
        raise TimeoutError

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def attachable(monkeypatch):
    fake = FakeWS()
    monkeypatch.setattr(appmod, "cdp_is_app", lambda port, timeout=1.5: True)
    monkeypatch.setattr(cdp, "list_targets", lambda port, timeout=2.0: [target()])
    monkeypatch.setattr("websockets.sync.client.connect", lambda *a, **k: fake)
    return fake


def test_attach_does_not_send_browser_or_page_close(attachable):
    session = cdp.CDPSession(9331)
    session.start()
    session.evaluate("document.title")
    session.close()
    methods = [message["method"] for message in attachable.sent]
    assert "Browser.close" not in methods
    assert "Page.close" not in methods
    assert attachable.closed is True, "disconnect closes the WebSocket only"


def test_evaluate_returns_a_value(attachable):
    with cdp.CDPSession(9331) as session:
        assert session.evaluate("document.title") == {"title": "x"}


def test_identity_requires_the_app_user_agent(monkeypatch):
    monkeypatch.setattr(appmod, "cdp_is_app", lambda port, timeout=1.5: False)
    with pytest.raises(MusicError) as exc:
        cdp.CDPSession(9331).start()
    assert exc.value.code == "CDP_NOT_VERIFIED"


def test_non_loopback_target_is_refused(monkeypatch):
    monkeypatch.setattr(appmod, "cdp_is_app", lambda port, timeout=1.5: True)
    remote = cdp.CDPTarget(
        id="x", type="page", title="", url="https://music.youtube.com/",
        ws_url="ws://10.0.0.5:9331/devtools/page/x",
    )
    monkeypatch.setattr(cdp, "list_targets", lambda port, timeout=2.0: [remote])
    with pytest.raises(MusicError) as exc:
        cdp.CDPSession(9331).start()
    assert exc.value.code == "CDP_UNAVAILABLE"


def test_list_targets_refuses_a_non_loopback_port():
    with pytest.raises(MusicError):
        cdp.list_targets(0)


def test_screenshot_writes_a_png_and_never_falls_back_to_desktop(tmp_path, monkeypatch):
    session = cdp.CDPSession(9331)
    monkeypatch.setattr(
        session, "call",
        lambda method, params=None: {"data": __import__("base64").b64encode(
            b"\x89PNG\r\n\x1a\npayload").decode()},
    )
    result = session.screenshot(tmp_path / "shot.png")
    assert result["ok"] is True
    assert result["fallback"] is False
    assert result["via"].startswith("cdp")
    assert (tmp_path / "shot.png").read_bytes().startswith(b"\x89PNG")


def test_approve_pending_only_clicks_the_matching_code(monkeypatch):
    clicked = {}

    class FakeSettingsSession:
        def __init__(self, *a, **k):
            pass

        def start(self):
            return self

        def close(self):
            return None

        def evaluate(self, expression):
            clicked["expression"] = expression
            return {"ok": True}

    monkeypatch.setattr(cdp, "list_targets", lambda port, timeout=2.0: [
        cdp.CDPTarget(id="s", type="page", title="Settings",
                      url="file:///x#/api-integrations/authentication",
                      ws_url="ws://127.0.0.1:9331/devtools/page/s")
    ])
    monkeypatch.setattr(cdp, "CDPSession", FakeSettingsSession)
    result = cdp.approve_pending(9331, "ABC123", timeout=2.0)
    assert result["approved"] is True
    assert "ABC123" in clicked["expression"]
    assert "Allow" in clicked["expression"]


def test_verify_requires_the_ua_and_a_ready_page(monkeypatch):
    monkeypatch.setattr(appmod, "cdp_version", lambda port, timeout=1.5: {
        "User-Agent": "YouTubeMusicforDesktop/1.8.4-rc.0", "Browser": "Chrome/150"
    })

    class FakeSession:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def verify_page(self):
            return {"port": 9331, "ready": True, "url": "https://music.youtube.com/"}

    monkeypatch.setattr(cdp, "CDPSession", FakeSession)
    evidence = cdp.verify(9331)
    assert evidence["verified"] is True
    assert evidence["page"]["ready"] is True
