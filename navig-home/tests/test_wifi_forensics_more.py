"""Extra forensic coverage: execution seams, boundaries, CLI text output, safety."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_home import wifi_forensics as wf
from navig_home import wifi_survey
from navig_home.commands.home import app
from navig_home.errors import NotConfigured, UsageError
from navig_home.providers.base import ProviderError

from test_wifi_forensics import TSHARK, ap, station, survey

runner = CliRunner()


def _proc(**kwargs):
    defaults = {"returncode": 0, "stdout": "", "stderr": ""}
    defaults.update(kwargs)
    return type("Proc", (), defaults)()


def test_parse_tshark_fields_ragged_row():
    frames = wf.parse_tshark_fields("AA:BB:CC:DD:EE:01\t")
    assert frames[0]["sa"] == "AA:BB:CC:DD:EE:01"
    assert frames[0]["probed_ssids"] == []


def test_fingerprint_he_evidence():
    result = wf.classify_frame({"sa": "02:11:22:33:44:55", "subtype": 4,
                                "he": True, "probed_ssids": ["A", "B", "C"]})
    assert any("HE" in item for item in result["evidence"])


def test_fingerprint_rows_sorted_by_confidence():
    rows = wf.fingerprint_frames(wf.parse_tshark_json(TSHARK), salt="fixed")
    assert [row["confidence"] for row in rows] == sorted(
        (row["confidence"] for row in rows), reverse=True)


def test_known_add_same_mac_twice_only_once(tmp_path):
    path = tmp_path / "known.yaml"
    wf.add_known("AA:BB:CC:DD:EE:01", path=path)
    wf.add_known("AA:BB:CC:DD:EE:01", "again", path=path)
    assert len(wf.list_known(path=path)) == 1
    assert wf.list_known(path=path)[0]["label"] == "again"


def test_known_hash_prefix_length():
    assert len(wf.hash_prefix("a" * 32)) == 12


def test_known_ap_file_invalid_yaml(tmp_path):
    path = tmp_path / "known-ap.yaml"
    path.write_text("networks: [", encoding="utf-8")
    with pytest.raises(Exception):
        wf.load_known_aps(path)


def test_known_ap_missing_file(tmp_path):
    assert wf.load_known_aps(tmp_path / "missing.yaml") == {}


def test_channels_adjacent_counts_aps():
    aps = [ap(bssid="AA:00:00:00:00:01", channel=1),
           ap(bssid="AA:00:00:00:00:02", channel=2),
           ap(bssid="AA:00:00:00:00:03", channel=11)]
    report = wf.analyze_channels(aps)
    channels = {row["channel"]: row for row in report["channels"]}
    assert channels[1]["adjacent"] == 1
    assert channels[11]["adjacent"] == 0


def test_channels_5ghz_has_no_2_4_recommendation():
    report = wf.analyze_channels([ap(channel=36, band="5GHz")])
    assert report["recommendation"]["channel"] is None


def test_rogue_clean_known_ap():
    report = wf.analyze_rogue([ap(bssid="AA:00:00:00:00:01", vendor="Known")],
                              known_aps={"HomeNet": ["AA:00:00:00:00:01"]})
    assert report["risk"] == 0
    assert report["findings"] == []


def test_heatmap_broken_yaml(tmp_path):
    path = tmp_path / "heatmap.yaml"
    path.write_text("samples: [", encoding="utf-8")
    with pytest.raises(Exception):
        wf.load_heatmap(path)


def test_heatmap_save_roundtrip(tmp_path):
    path = tmp_path / "heatmap.yaml"
    data = {"version": 1, "samples": [{"place": "x", "ssid": "y", "rssi": -50}]}
    wf.save_heatmap(data, path)
    assert wf.load_heatmap(path)["samples"][0]["place"] == "x"


def test_analytics_invalid_times_are_unknown():
    payload = survey(stations=[station(first="bad", last="bad")])
    assert wf.analytics(payload)["dwell"]["unknown"] == 1


def test_wids_high_deauth_rate_is_risk():
    frames = [{"subtype": 12, "ssid": "", "bssid": "AA:BB:CC:DD:EE:01"}
              for _ in range(12)]
    report = wf.analyze_wids(frames, capture_seconds=5)
    finding = next(finding for finding in report["findings"]
                   if finding["id"] == "deauth")
    assert finding["severity"] == "risk"


def test_wids_disruption_when_both_present():
    report = wf.analyze_wids([{"subtype": 12}, {"subtype": 10}],
                             capture_seconds=10)
    assert any(finding["id"] == "disruption" for finding in report["findings"])


def test_wids_zero_capture_seconds_uses_one():
    report = wf.analyze_wids([{"subtype": 12}])
    assert report["rates"]["deauth_per_second"] == 1.0


def test_capture_bundle_overwrites_an_existing_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(wf, "_resolve_backend", lambda backend, config=None: "local")
    monkeypatch.setattr(wf, "_local_bundle", lambda s, b, c, r: {"csv": b"a"})
    target = tmp_path / "cap"
    target.mkdir()
    (target / "stale.txt").write_text("old", encoding="utf-8")
    wf.capture_bundle(seconds=5, band="bg", out_dir=target)
    assert not (target / "stale.txt").exists()


def test_read_capture_files_work(tmp_path):
    csv_path = tmp_path / "a.csv"
    csv_path.write_text("BSSID\n", encoding="utf-8")
    pcap_path = tmp_path / "a.pcap"
    pcap_path.write_bytes(b"x")
    capture = {"files": {"csv": str(csv_path), "pcap": str(pcap_path)}}
    assert "BSSID" in wf.read_capture_csv(capture)
    assert wf.read_capture_pcap(capture) == pcap_path


def test_run_tshark_missing_pcap(tmp_path):
    with pytest.raises(UsageError):
        wf.run_tshark_json(tmp_path / "missing.pcap")


def test_run_tshark_local_missing_tshark(monkeypatch, tmp_path):
    pcap = tmp_path / "x.pcap"
    pcap.write_bytes(b"x")
    monkeypatch.setattr(wf, "tshark_available", lambda: "")
    monkeypatch.setattr(wf.wifi_survey, "resolve_backend",
                        lambda backend, config=None: "local")
    with pytest.raises(NotConfigured) as excinfo:
        wf.run_tshark_json(pcap, backend="local")
    assert "tshark" in str(excinfo.value)


def test_run_tshark_local_success(monkeypatch, tmp_path):
    pcap = tmp_path / "x.pcap"
    pcap.write_bytes(b"x")
    monkeypatch.setattr(wf, "tshark_available", lambda: "tshark")
    monkeypatch.setattr(wf.wifi_survey, "resolve_backend",
                        lambda backend, config=None: "local")
    text = wf.run_tshark_json(pcap, backend="local",
                              runner=lambda *a, **k: _proc(stdout=TSHARK))
    assert "packets" in text


def test_run_tshark_local_failure(monkeypatch, tmp_path):
    pcap = tmp_path / "x.pcap"
    pcap.write_bytes(b"x")
    monkeypatch.setattr(wf, "tshark_available", lambda: "tshark")
    monkeypatch.setattr(wf.wifi_survey, "resolve_backend",
                        lambda backend, config=None: "local")
    with pytest.raises(ProviderError):
        wf.run_tshark_json(pcap, backend="local",
                           runner=lambda *a, **k: _proc(returncode=1, stderr="bad"))


def test_capture_cli_text(monkeypatch, tmp_path):
    monkeypatch.setattr(wf, "capture_bundle", lambda **kwargs: {
        "ok": True, "dir": str(tmp_path), "backend": "vm", "seconds": 5,
        "band": "abg", "captured_at": "2026-10-22T10:00:00+00:00",
        "files": {"csv": str(tmp_path / "c.csv")}})
    monkeypatch.setattr(wf, "read_capture_csv", lambda result: "")
    monkeypatch.setattr(wifi_survey, "parse_access_points", lambda text, band="abg": [])
    monkeypatch.setattr(wifi_survey, "summarize", lambda aps, stations: {})
    result = runner.invoke(app, ["wifi", "capture", "--seconds", "5"])
    assert result.exit_code == 0
    assert "captured 5s" in result.output
    assert "passive" in result.output


def test_fingerprint_cli_text(monkeypatch, tmp_path):
    pcap = tmp_path / "x.pcap"
    pcap.write_bytes(b"x")
    monkeypatch.setattr(wf, "run_tshark_json",
                        lambda source, backend="auto": TSHARK)
    result = runner.invoke(app, ["wifi", "fingerprint", "--pcap", str(pcap)])
    assert result.exit_code == 0
    assert "AP" in result.output or "ap" in result.output
    assert "evidence-based" in result.output


def test_known_add_invalid_mac_is_exit2(monkeypatch, tmp_path):
    monkeypatch.setattr(wf, "known_path", lambda: tmp_path / "known.yaml")
    result = runner.invoke(app, ["wifi", "known", "add", "nope"])
    assert result.exit_code == 2
    assert "MAC" in result.output


def test_heatmap_sample_requires_label(monkeypatch):
    monkeypatch.setattr(wifi_survey, "survey", lambda **kwargs: survey())
    result = runner.invoke(app, ["wifi", "heatmap", "sample"])
    assert result.exit_code == 2
    assert "--label" in result.output


def test_6ghz_capture_boundary():
    result = runner.invoke(app, ["wifi", "capture", "--band", "6"])
    assert result.exit_code == 2
    assert "6 GHz" in result.output


def test_history_cli_text(monkeypatch):
    monkeypatch.setattr(wf, "HistoryStore", lambda: _History())
    result = runner.invoke(app, ["wifi", "history"])
    assert result.exit_code == 0
    assert "observation" in result.output


class _History:
    def prune(self, days=30):
        return 0

    def trends(self, ssid="", limit=20):
        return []

    def close(self):
        return None


def test_analytics_cli_text(monkeypatch):
    monkeypatch.setattr(wifi_survey, "survey", lambda **kwargs: survey())
    result = runner.invoke(app, ["wifi", "analytics"])
    assert result.exit_code == 0
    assert "Metric" in result.output
    assert "station identifiers" in result.output


def test_channels_cli_text(monkeypatch):
    monkeypatch.setattr(wifi_survey, "survey", lambda **kwargs: survey())
    result = runner.invoke(app, ["wifi", "channels"])
    assert result.exit_code == 0
    assert "recommended channel" in result.output
    assert "not airtime" in result.output


def test_wids_cli_risk_exit_one(monkeypatch, tmp_path):
    pcap = tmp_path / "x.pcap"
    pcap.write_bytes(b"x")
    frames = json.dumps({"packets": [
        {"_source": {"layers": {"wlan": {"wlan.fc.subtype": "12"}}}}] * 12})
    monkeypatch.setattr(wf, "run_tshark_json", lambda source, backend="auto": frames)
    result = runner.invoke(app, ["wifi", "wids", "--pcap", str(pcap),
                                 "--seconds", "5"])
    assert result.exit_code == 1
    assert "deauth" in result.output
