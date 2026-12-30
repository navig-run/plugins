"""`navig devnet http` / `diff` CLI output — hermetic (history in a tmp dir, the
repeater engine patched), so no real network and no real space's .navig."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from navig_devnet import history
from navig_devnet.commands.devnet import devnet_app

runner = CliRunner()


@pytest.fixture
def hist_dir(tmp_path, monkeypatch):
    d = tmp_path / ".navig" / "devnet"
    d.mkdir(parents=True)
    monkeypatch.setattr(history, "_history_dir", lambda: d)
    return d


def _result(body="same", headers=None, status=200, truncated=False, body_len=None):
    return {
        "request": {"method": "GET", "url": "http://x/", "headers": [], "body_len": 0},
        "response": {
            "status": status, "reason": "OK",
            "headers": headers if headers is not None else [["content-type", "text/plain"]],
            "content_type": "text/plain", "body": body,
            "body_len": len(body) if body_len is None else body_len,
            "body_truncated": truncated, "final_url": "http://x/",
        },
        "redirects": [], "elapsed_ms": 1.0,
    }


def test_diff_reports_a_header_change_when_bodies_match(hist_dir):
    history.record(_result(headers=[["Content-Type", "text/plain"], ["X-Old", "1"]]))
    history.record(_result(headers=[["content-type", "application/json"], ["X-New", "2"]]))
    res = runner.invoke(devnet_app, ["diff", "1", "2"], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    assert "header content-type" in res.output
    assert "application/json" in res.output
    assert "+ header x-new" in res.output
    assert "- header x-old" in res.output
    assert "responses identical" not in res.output


def test_diff_identical_only_when_headers_match_too(hist_dir):
    history.record(_result(headers=[["Content-Type", "text/plain"]]))
    history.record(_result(headers=[["content-type", "text/plain"]]))  # names case-insensitive
    res = runner.invoke(devnet_app, ["diff", "1", "2"], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    assert "responses identical" in res.output
    assert "header" not in res.output.replace("headers, body", "")


def test_truncated_body_hint_does_not_promise_json_has_more(hist_dir, monkeypatch):
    from navig_devnet import http_repeater

    monkeypatch.setattr(
        http_repeater, "send_sync",
        lambda *a, **k: _result(body="x" * 10, truncated=True, body_len=999_999),
    )
    res = runner.invoke(devnet_app, ["http", "GET", "http://x/", "--no-save"], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    assert "truncated" in res.output
    assert "for the full captured body" not in res.output
    assert "capped at 256 KiB" in res.output
