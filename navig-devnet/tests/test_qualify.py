"""`navig devnet qualify`: signals come from what was observed, and a dead site fails."""

from __future__ import annotations

import httpx
import pytest
from typer.testing import CliRunner

from navig_devnet import qualify
from navig_devnet.commands.devnet import devnet_app


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.host == "bare.example":
        return httpx.Response(200, text="<title>Bare</title>", headers={"x-powered-by": "PHP/5"})
    if request.url.host == "good.example":
        return httpx.Response(
            200,
            text="<a href=/legal-notice>Legal notice</a> <a>Privacy</a>",
            headers={"strict-transport-security": "max-age=1", "content-security-policy": "x"},
        )
    if request.url.host == "hop.example":
        return httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})
    raise httpx.ConnectError("refused", request=request)


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr("navig_devnet.crawl.check_url", _guard)
    monkeypatch.setattr(qualify, "ssl_inspect", lambda *_a, **_k: {"days_left": 10, "verified": True})


def _guard(url, _policy):
    if "127.0.0.1" in url:
        raise ValueError("blocked")


def test_signals_ranking_and_guarded_redirect():
    rows = qualify.qualify(
        [{"url": "good.example"}, {"url": "bare.example", "company": "Bare"}, {"url": "gone.example"},
         {"url": "hop.example"}],
        transport=httpx.MockTransport(handler),
    )
    by_url = {r["url"]: r for r in rows}
    assert by_url["https://good.example"]["signals"] == ["tls-expires-10d"]
    assert by_url["https://bare.example"]["signals"] == [
        "tls-expires-10d", "no-hsts", "no-csp", "no-legal-notice", "no-privacy-mention", "stack:PHP/5",
    ]
    assert by_url["https://gone.example"]["signals"] == ["unreachable"]
    assert "blocked" in by_url["https://hop.example"]["error"]
    assert rows[0]["company"] == "Bare"


def test_targets_file_and_empty_call(tmp_path):
    csv_file = tmp_path / "list.csv"
    csv_file.write_text("company,url\nA,a.example\nB,\n", encoding="utf-8")
    assert qualify.read_targets(csv_file) == [{"company": "A", "url": "a.example"}]
    plain = tmp_path / "list.txt"
    plain.write_text("# c\nb.example\n", encoding="utf-8")
    assert qualify.read_targets(plain) == [{"url": "b.example"}]
    assert CliRunner().invoke(devnet_app, ["qualify"]).exit_code == 1
