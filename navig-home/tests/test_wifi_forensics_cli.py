"""Forensic CLI wiring: capture, fingerprint, known, presence, channels, rogue, heatmap,
analytics, WIDS, history, 6 GHz boundary."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from navig_home import wifi_forensics as wf
from navig_home import wifi_survey
from navig_home.commands.home import app
from navig_home.errors import NotConfigured

runner = CliRunner()
README = Path(__file__).resolve().parents[1] / "README.md"


def payload() -> dict:
    aps = [{"ssid": "HomeNet", "bssid": "AA:BB:CC:DD:EE:01", "channel": 6,
            "band": "2.4GHz", "rssi": -45, "security": "WPA2",
            "vendor": "Example", "beacons": 100}]
    stations = [{"mac": "AA:BB:CC:DD:EE:02", "vendor": "Example", "rssi": -55,
                 "associated_bssid": "AA:BB:CC:DD:EE:01",
                 "probed_ssids": ["HomeNet"], "first_seen": "2026-10-22 10:00:00",
                 "last_seen": "2026-10-22 10:00:10"}]
    return {"ok": True, "backend": "vm", "seconds": 5, "band": "abg",
            "captured_at": "2026-10-22T10:00:00+00:00",
            "summary": {"access_points": 1, "stations": 1}, "aps": aps,
            "stations": stations, "identifiers": "redacted", "probes": False}


def test_forensic_commands_registered():
    result = runner.invoke(app, ["wifi", "--help"])
    assert result.exit_code == 0
    for verb in ("capture", "fingerprint", "known", "presence", "channels",
                 "rogue", "heatmap", "analytics", "wids", "history"):
        assert verb in result.output


def test_capture_cli_json(monkeypatch, tmp_path):
    monkeypatch.setattr(wf, "capture_bundle", lambda **kwargs: {
        "ok": True, "dir": str(tmp_path), "backend": "vm", "seconds": 5,
        "band": "abg", "captured_at": "2026-10-22T10:00:00+00:00",
        "files": {"csv": str(tmp_path / "c.csv"), "pcap": str(tmp_path / "c.pcap")}})
    monkeypatch.setattr(wf, "read_capture_csv", lambda result: "")
    monkeypatch.setattr(wifi_survey, "parse_access_points", lambda text, band="abg": [])
    monkeypatch.setattr(wifi_survey, "summarize", lambda aps, stations: {})
    monkeypatch.setattr(wf, "record_survey", lambda payload: 1)
    result = runner.invoke(app, ["wifi", "capture", "--seconds", "5", "--json"])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["backend"] == "vm"
    assert body["dir"] == str(tmp_path)


def test_fingerprint_cli_json(monkeypatch, tmp_path):
    pcap = tmp_path / "x.pcap"
    pcap.write_bytes(b"pcap")
    monkeypatch.setattr(wf, "run_tshark_json", lambda source, backend="auto": json.dumps(
        {"packets": []}))
    result = runner.invoke(app, ["wifi", "fingerprint", "--pcap", str(pcap),
                                 "--json"])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["count"] == 0
    assert body["identifiers"] == "hashed"


def test_fingerprint_cli_missing_tshark_is_exit2(monkeypatch, tmp_path):
    pcap = tmp_path / "x.pcap"
    pcap.write_bytes(b"pcap")

    def missing(source, backend="auto"):
        raise NotConfigured("tshark is not installed", "install tshark or use the VM")

    monkeypatch.setattr(wf, "run_tshark_json", missing)
    result = runner.invoke(app, ["wifi", "fingerprint", "--pcap", str(pcap)])
    assert result.exit_code == 2
    assert "tshark" in result.output


def test_known_add_list_remove_cli(tmp_path, monkeypatch):
    known_file = tmp_path / "known.yaml"
    monkeypatch.setattr(wf, "known_path", lambda: known_file)
    added = runner.invoke(app, ["wifi", "known", "add", "AA:BB:CC:DD:EE:01",
                                "--label", "phone"])
    assert added.exit_code == 0, added.output
    assert "AA:BB:CC:DD:EE:01" not in added.output
    listed = runner.invoke(app, ["wifi", "known", "list", "--json"])
    devices = json.loads(listed.output)["devices"]
    assert devices[0]["label"] == "phone"
    assert "AA:BB:CC:DD:EE:01" not in listed.output
    removed = runner.invoke(app, ["wifi", "known", "remove", devices[0]["hash"]])
    assert removed.exit_code == 0
    assert json.loads(runner.invoke(app, ["wifi", "known", "list", "--json"]).output)[
        "count"] == 0


def test_presence_once_json(monkeypatch, tmp_path):
    monkeypatch.setattr(wf, "known_path", lambda: tmp_path / "known.yaml")
    wf.add_known("AA:BB:CC:DD:EE:02", "phone", path=tmp_path / "known.yaml")
    monkeypatch.setattr(wf, "ensure_salt", lambda: "fixed-salt")
    monkeypatch.setattr(wifi_survey, "survey", lambda **kwargs: payload())
    result = runner.invoke(app, ["wifi", "presence", "--once", "--json"])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    # The fixture MAC is not a valid observed station under the random MAC rules; the
    # command still reports a valid presence shape.
    assert "arrivals" in body
    assert body["identifiers"] == "hashed"


def test_presence_text(monkeypatch):
    monkeypatch.setattr(wifi_survey, "survey", lambda **kwargs: payload())
    result = runner.invoke(app, ["wifi", "presence", "--once"])
    assert result.exit_code == 0
    assert "poll 1" in result.output


def test_channels_cli(monkeypatch):
    monkeypatch.setattr(wifi_survey, "survey", lambda **kwargs: payload())
    result = runner.invoke(app, ["wifi", "channels", "--json"])
    assert result.exit_code == 0
    body = json.loads(result.output)
    assert body["channels"][0]["channel"] == 6
    assert "recommendation" in body


def test_rogue_cli_risk_exit_one(monkeypatch):
    bad = payload()
    bad["aps"].append({**bad["aps"][0], "bssid": "AA:BB:CC:DD:EE:99",
                       "security": "Open"})
    monkeypatch.setattr(wifi_survey, "survey", lambda **kwargs: bad)
    monkeypatch.setattr(wf, "load_known_aps", lambda: {})
    result = runner.invoke(app, ["wifi", "rogue"])
    assert result.exit_code == 1
    assert "security varies" in result.output


def test_rogue_cli_json(monkeypatch):
    monkeypatch.setattr(wifi_survey, "survey", lambda **kwargs: payload())
    monkeypatch.setattr(wf, "load_known_aps", lambda: {})
    result = runner.invoke(app, ["wifi", "rogue", "--json"])
    body = json.loads(result.output)
    assert body["risk"] == 0
    assert result.exit_code == 0


def test_heatmap_sample_and_list(monkeypatch, tmp_path):
    monkeypatch.setattr(wf, "heatmap_path", lambda: tmp_path / "heatmap.yaml")
    monkeypatch.setattr(wifi_survey, "survey", lambda **kwargs: payload())
    sample = runner.invoke(app, ["wifi", "heatmap", "sample", "--label", "kitchen"])
    assert sample.exit_code == 0
    listed = runner.invoke(app, ["wifi", "heatmap", "--json"])
    assert listed.exit_code == 0
    body = json.loads(listed.output)
    assert body["rows"][0]["place"] == "kitchen"


def test_heatmap_csv_export(monkeypatch, tmp_path):
    monkeypatch.setattr(wf, "heatmap_path", lambda: tmp_path / "heatmap.yaml")
    monkeypatch.setattr(wifi_survey, "survey", lambda **kwargs: payload())
    runner.invoke(app, ["wifi", "heatmap", "sample", "--label", "hall"])
    target = tmp_path / "heat.csv"
    result = runner.invoke(app, ["wifi", "heatmap", "--csv", str(target)])
    assert result.exit_code == 0
    assert target.exists()


def test_analytics_cli(monkeypatch):
    monkeypatch.setattr(wifi_survey, "survey", lambda **kwargs: payload())
    result = runner.invoke(app, ["wifi", "analytics", "--json"])
    assert result.exit_code == 0
    body = json.loads(result.output)
    assert body["access_points"] == 1
    assert "mac" not in json.dumps(body).lower()


def test_wids_cli(monkeypatch, tmp_path):
    pcap = tmp_path / "x.pcap"
    pcap.write_bytes(b"pcap")
    frames = json.dumps({"packets": []})
    monkeypatch.setattr(wf, "run_tshark_json", lambda source, backend="auto": frames)
    result = runner.invoke(app, ["wifi", "wids", "--pcap", str(pcap), "--json"])
    assert result.exit_code == 0
    assert json.loads(result.output)["counts"]["deauth"] == 0


def test_history_cli_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(wf, "HistoryStore", lambda: _FakeHistory())
    result = runner.invoke(app, ["wifi", "history", "--json"])
    assert result.exit_code == 0
    body = json.loads(result.output)
    assert body["count"] == 0


class _FakeHistory:
    def prune(self, days=30):
        return 0

    def trends(self, ssid="", limit=20):
        return []

    def close(self):
        return None


def test_6ghz_boundary_is_exit_two(monkeypatch):
    result = runner.invoke(app, ["wifi", "survey", "--band", "6"])
    assert result.exit_code == 2
    assert "6 GHz" in result.output
    assert "MT7610U" in result.output


def test_readme_documents_forensic_lab():
    text = README.read_text(encoding="utf-8")
    assert "## Forensic Wi-Fi lab (passive)" in text
    for command in ("wifi capture", "wifi fingerprint", "wifi known",
                    "wifi presence", "wifi channels", "wifi rogue",
                    "wifi heatmap", "wifi analytics", "wifi wids", "wifi history"):
        assert command in text
    assert "passive" in text.lower()
    assert "salted" in text.lower()
    assert "6 GHz" in text
