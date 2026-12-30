"""Installed-app identity: executable, settings, ports, and what counts as "the app"."""

from __future__ import annotations


from navig_youtube_music import app as appmod


def test_cdp_port_is_read_from_the_process_command_line():
    assert appmod.cdp_port_from_cmdline(
        [r"C:\Apps\ytmdesktop.exe", "--remote-debugging-port=9331"]
    ) == 9331
    assert appmod.cdp_port_from_cmdline(
        [r"C:\Apps\ytmdesktop.exe", "--remote-debugging-port", "9331"]
    ) == 9331
    assert appmod.cdp_port_from_cmdline([r"C:\Apps\ytmdesktop.exe"]) is None
    assert appmod.cdp_port_from_cmdline(["--remote-debugging-port=0"]) is None


def test_api_settings_are_parsed_from_the_app_yml(tmp_path):
    settings = tmp_path / "app-settings.yml"
    settings.write_text(
        "api:\n  enabled: true\n  port: 13091\n  authRequired: true\n"
        "app:\n  autoupdate: true\n",
        encoding="utf-8",
    )
    parsed = appmod.read_api_settings(tmp_path)
    assert parsed["configured"] is True
    assert parsed["enabled"] is True
    assert parsed["port"] == 13091
    assert parsed["auth_required"] is True


def test_api_settings_out_of_range_port_is_reported_not_trusted(tmp_path):
    settings = tmp_path / "app-settings.yml"
    settings.write_text("api:\n  enabled: true\n  port: 80\n", encoding="utf-8")
    parsed = appmod.read_api_settings(tmp_path)
    assert parsed["port"] == appmod.DEFAULT_API_PORT
    assert "outside the app's supported" in parsed["error"]


def test_missing_settings_are_offline_not_guessed(tmp_path):
    parsed = appmod.read_api_settings(tmp_path)
    assert parsed["configured"] is False
    assert parsed["port"] == appmod.DEFAULT_API_PORT
    assert parsed["error"]


def test_devtools_active_port_file(tmp_path):
    (tmp_path / "DevToolsActivePort").write_text("9331\n/devtools/browser/abc\n", encoding="utf-8")
    assert appmod.devtools_active_port(tmp_path) == 9331
    (tmp_path / "DevToolsActivePort").write_text("nope\n", encoding="utf-8")
    assert appmod.devtools_active_port(tmp_path) is None


def test_user_data_dir_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv(appmod.USER_DATA_ENV, str(tmp_path))
    assert appmod.default_user_data_dir() == tmp_path


def test_loopback_guard_accepts_http_and_websocket_but_rejects_remote():
    for url in (
        "http://127.0.0.1:13091/",
        "http://localhost:9331/json/version",
        "ws://127.0.0.1:9331/devtools/page/abc",
        "wss://[::1]:9331/x",
    ):
        assert appmod.is_loopback_url(url) is True, url
    for url in ("http://example.com/", "ws://10.0.0.5:9331/x", "file:///tmp/x", "garbage"):
        assert appmod.is_loopback_url(url) is False, url


def test_cdp_identity_requires_the_app_user_agent(monkeypatch):
    seen = {}

    def fake_json(url, timeout=1.5):
        seen["url"] = url
        return {"User-Agent": "Mozilla/5.0 YouTubeMusicforDesktop/1.8.4-rc.0 Chrome/150"}

    monkeypatch.setattr(appmod, "http_json", fake_json)
    assert appmod.cdp_is_app(9331) is True
    assert "127.0.0.1:9331/json/version" in seen["url"]

    monkeypatch.setattr(appmod, "http_json", lambda url, timeout=1.5: {"User-Agent": "Chrome/150"})
    assert appmod.cdp_is_app(9331) is False, "plain Chrome must never be driven as the app"

    monkeypatch.setattr(appmod, "http_json", lambda url, timeout=1.5: None)
    assert appmod.cdp_is_app(9331) is False, "a dead port is not the app"


def test_api_identity_requires_the_ytmdesktop_name(monkeypatch):
    monkeypatch.setattr(appmod, "http_json", lambda url, timeout=1.5: {"name": "YTMDesktop2 Api"})
    assert appmod.api_is_app(13091) is True
    monkeypatch.setattr(appmod, "http_json", lambda url, timeout=1.5: {"name": "some other api"})
    assert appmod.api_is_app(13091) is False


def test_main_process_prefers_the_one_with_a_debug_port():
    procs = [
        appmod.AppProcess(pid=5, name="ytmdesktop.exe", exe="x", cmdline=["--type=renderer"]),
        appmod.AppProcess(pid=3, name="ytmdesktop.exe", exe="x",
                          cmdline=["ytmdesktop.exe", "--remote-debugging-port=9331"]),
    ]
    main = appmod.main_process(procs)
    assert main is not None
    assert main.pid == 3
    assert main.cdp_port == 9331


def test_exe_identity_of_a_missing_path_is_honest(tmp_path):
    identity = appmod.exe_identity(tmp_path / "nope.exe")
    assert identity.exists is False
    assert identity.version == ""


def test_exposure_classifies_loopback_and_wildcard(monkeypatch):
    monkeypatch.setattr(appmod, "listening_addresses", lambda port: ["127.0.0.1"])
    assert appmod.exposure(13091)["loopback_only"] is True
    monkeypatch.setattr(appmod, "listening_addresses", lambda port: ["0.0.0.0", "::"])
    exposure = appmod.exposure(13091)
    assert exposure["loopback_only"] is False
    assert exposure["scope"] == "any-interface"
    monkeypatch.setattr(appmod, "listening_addresses", lambda port: [])
    assert appmod.exposure(13091)["verified"] is False
