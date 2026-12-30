"""Passive forensics: hashing, parsing, fingerprint, channels, rogue, heatmap, WIDS,
analytics, history, captures. No network, no VM, no tshark."""

from __future__ import annotations

import csv
import json
import os
import stat
from pathlib import Path

import pytest

from navig_home import wifi_forensics as wf
from navig_home.errors import HomeError, NotConfigured, UsageError
from navig_home.providers.base import ProviderError


def packet(*, sa="AA:BB:CC:DD:EE:01", bssid="", subtype=4, ssid="", rssi=-55,
           rates="1,2,11,54", ht=False, vht=False, he=False, freq=2437,
           probes=None, vendor="") -> dict:
    wlan = {
        "wlan.sa": sa, "wlan.bssid": bssid or sa,
        "wlan.fc.type": "0", "wlan.fc.subtype": str(subtype),
        "wlan.supported_rates": rates,
    }
    if ssid:
        wlan["wlan.ssid"] = ssid
    if ht:
        wlan["wlan.ht.capabilities"] = "1"
    if vht:
        wlan["wlan.vht.capabilities"] = "1"
    if he:
        wlan["wlan.he.capabilities"] = "1"
    if probes:
        wlan["wlan.probe.ssid"] = probes
    if vendor:
        wlan["wlan.tag.vendor.oui"] = vendor
    return {"_source": {"layers": {
        "wlan": wlan,
        "radiotap": {"radiotap.dbm_antsignal": str(rssi)},
        "wlan_radio": {"wlan_radio.frequency": str(freq)},
    }}}


def tshark_json(*packets) -> str:
    return json.dumps({"packets": list(packets)})


TSHARK = tshark_json(
    packet(sa="AA:BB:CC:DD:EE:01", subtype=8, ssid="HomeNet", rssi=-40),
    packet(sa="AA:BB:CC:DD:EE:02", probes=["Home", "Cafe", "Work"], vht=True,
           rssi=-60),
    packet(sa="AA:BB:CC:DD:EE:03", ht=True, rssi=-70),
)


def ap(ssid="HomeNet", bssid="AA:BB:CC:DD:EE:01", channel=6, band="2.4GHz",
       rssi=-45, security="WPA2", vendor="Example Vendor", beacons=100) -> dict:
    return {"ssid": ssid, "bssid": bssid, "channel": channel, "band": band,
            "rssi": rssi, "security": security, "vendor": vendor,
            "beacons": beacons}


def station(mac="AA:BB:CC:DD:EE:02", rssi=-55, bssid="AA:BB:CC:DD:EE:01",
            probes=None, first="2026-10-22 10:00:00", last="2026-10-22 10:00:10"):
    return {"mac": mac, "vendor": "Example", "rssi": rssi,
            "associated_bssid": bssid, "probed_ssids": probes or [],
            "first_seen": first, "last_seen": last}


def survey(aps=None, stations=None) -> dict:
    aps = aps if aps is not None else [ap()]
    stations = stations if stations is not None else [station()]
    return {"captured_at": "2026-10-22T10:00:00+00:00", "backend": "vm",
            "band": "abg", "seconds": 30, "aps": aps, "stations": stations,
            "summary": {"access_points": len(aps), "stations": len(stations)}}


# ── salt / hashes / known devices ──────────────────────────────────────


def test_device_hash_is_stable_and_salted():
    first = wf.device_hash("AA:BB:CC:DD:EE:FF", salt="salt-a")
    same = wf.device_hash("aa:bb:cc:dd:ee:ff", salt="salt-a")
    other = wf.device_hash("AA:BB:CC:DD:EE:FF", salt="salt-b")
    assert first == same
    assert first != other
    assert len(first) == 32
    assert "AA:BB:CC" not in first


def test_device_hash_rejects_junk():
    with pytest.raises(UsageError):
        wf.device_hash("not-a-mac")


def test_ensure_salt_creates_owner_only_file(isolated_home):
    salt = wf.ensure_salt()
    assert len(salt) == 32
    assert wf.ensure_salt() == salt
    target = isolated_home / "home" / "wifi-salt"
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_known_store_add_list_update_remove(tmp_path):
    path = tmp_path / "known.yaml"
    added = wf.add_known("AA:BB:CC:DD:EE:01", "phone", path=path)
    assert added["updated"] is False
    text = path.read_text(encoding="utf-8")
    assert "AA:BB:CC" not in text
    assert "phone" in text
    listed = wf.list_known(path=path)
    assert listed[0]["label"] == "phone"
    wf.add_known("AA:BB:CC:DD:EE:01", "renamed", path=path)
    assert wf.list_known(path=path)[0]["label"] == "renamed"
    removed = wf.remove_known(listed[0]["hash"], path=path)
    assert removed["count"] == 1
    assert wf.list_known(path=path) == []


def test_remove_known_by_label(tmp_path):
    path = tmp_path / "known.yaml"
    wf.add_known("AA:BB:CC:DD:EE:01", "phone", path=path)
    assert wf.remove_known("phone", path=path)["count"] == 1


def test_known_store_tolerates_missing_file(tmp_path):
    assert wf.list_known(path=tmp_path / "missing.yaml") == []


def test_known_store_broken_yaml_raises(tmp_path):
    path = tmp_path / "known.yaml"
    path.write_text("devices: [unclosed\n", encoding="utf-8")
    with pytest.raises(HomeError):
        wf.load_known(path)


# ── tshark parsing ─────────────────────────────────────────────────────


def test_parse_tshark_json_reads_frames():
    frames = wf.parse_tshark_json(TSHARK)
    assert len(frames) == 3
    first = frames[0]
    assert first["sa"] == "AA:BB:CC:DD:EE:01"
    assert first["ssid"] == "HomeNet"
    assert first["subtype"] == 8
    assert first["rssi"] == -40
    assert first["channel"] == 6


def test_parse_tshark_json_rates_and_probes():
    frames = wf.parse_tshark_json(TSHARK)
    assert frames[1]["probed_ssids"] == ["Home", "Cafe", "Work"]
    assert frames[0]["supported_rates"] == ["1", "2", "11", "54"]


def test_parse_tshark_json_capabilities():
    frames = wf.parse_tshark_json(TSHARK)
    assert frames[1]["vht"] is True
    assert frames[2]["ht"] is True


def test_parse_tshark_json_handles_bad_input():
    assert wf.parse_tshark_json("not json") == []
    assert wf.parse_tshark_json("{}") == []
    assert wf.parse_tshark_json("[]") == []


def test_parse_tshark_fields():
    text = ("AA:BB:CC:DD:EE:01\tAA:BB:CC:DD:EE:01\t0\t8\tHomeNet\t-40\t1,2\t1\t\t\t"
            "Example\t\n")
    frames = wf.parse_tshark_fields(text)
    assert frames[0]["ssid"] == "HomeNet"
    assert frames[0]["rssi"] == -40
    assert frames[0]["ht"] is True
    assert frames[0]["vht"] is False


def test_parse_tshark_fields_skips_blank_lines():
    assert wf.parse_tshark_fields("\n\n") == []


def test_channel_from_frequency():
    assert wf.channel_from_frequency(2437) == 6
    assert wf.channel_from_frequency(5745) == 149
    assert wf.channel_from_frequency(5000) == 0
    assert wf.channel_from_frequency(0) == 0


def test_frames_to_aps_groups_beacons():
    frames = wf.parse_tshark_json(TSHARK)
    aps = wf.frames_to_aps(frames)
    assert aps[0]["ssid"] == "HomeNet"
    assert aps[0]["channel"] == 6
    assert aps[0]["band"] == "2.4GHz"


# ── fingerprinting ─────────────────────────────────────────────────────


def test_classify_beacon_is_ap():
    result = wf.classify_frame({"sa": "AA:BB:CC:DD:EE:01", "ssid": "Home",
                                "subtype": 8, "type": 0})
    assert result["kind"] == "ap"
    assert result["confidence"] >= 0.9


def test_classify_random_probe_phone():
    result = wf.classify_frame({"sa": "02:11:22:33:44:55", "subtype": 4,
                                "probed_ssids": ["A", "B", "C"]})
    assert result["kind"] == "phone"
    assert any("randomised" in item for item in result["evidence"])


def test_classify_random_single_probe_iot():
    result = wf.classify_frame({"sa": "02:11:22:33:44:55", "subtype": 4,
                                "probed_ssids": ["A"]})
    assert result["kind"] == "iot"


def test_classify_vendor_camera_and_tv():
    assert wf.classify_frame({"sa": "00:11:22:33:44:55", "subtype": 4},
                             vendor="Hikvision")["kind"] == "camera"
    assert wf.classify_frame({"sa": "00:11:22:33:44:55", "subtype": 4},
                             vendor="Samsung Electronics")["kind"] == "tv"


def test_classify_laptop_and_unknown():
    laptop = wf.classify_frame({"sa": "00:11:22:33:44:55", "subtype": 4,
                                "ht": True, "probed_ssids": ["Home"]})
    assert laptop["kind"] == "laptop"
    unknown = wf.classify_frame({"sa": "00:11:22:33:44:55", "subtype": 4})
    assert unknown["kind"] == "unknown"


def test_fingerprint_frames_hashes_by_default():
    rows = wf.fingerprint_frames(wf.parse_tshark_json(TSHARK), salt="fixed")
    assert all(row["identifier"] != row.get("mac") for row in rows)
    assert {row["kind"] for row in rows} >= {"ap", "phone"}


def test_fingerprint_frames_full_identifiers():
    rows = wf.fingerprint_frames(wf.parse_tshark_json(TSHARK), identifiers=True)
    assert rows[0]["identifier"].count(":") == 5


def test_fingerprint_rows_have_confidence_and_evidence():
    rows = wf.fingerprint_frames(wf.parse_tshark_json(TSHARK), salt="fixed")
    assert all(0 <= row["confidence"] <= 1 for row in rows)
    assert all(row["evidence"] for row in rows)


# ── channels ──────────────────────────────────────────────────────────


def test_analyze_channels_counts_and_overlap():
    aps = [ap(bssid="AA:00:00:00:00:01", channel=1, rssi=-40, beacons=50),
           ap(bssid="AA:00:00:00:00:02", channel=1, rssi=-60, beacons=20),
           ap(bssid="AA:00:00:00:00:03", channel=6, rssi=-50, beacons=10)]
    report = wf.analyze_channels(aps)
    channels = {row["channel"]: row for row in report["channels"]}
    assert channels[1]["aps"] == 2
    assert channels[1]["strongest_rssi"] == -40
    assert channels[1]["co_channel"] == 2
    assert channels[1]["beacons"] == 70


def test_analyze_channels_recommends_least_busy_1_6_11():
    aps = [ap(bssid="AA:00:00:00:00:01", channel=1, beacons=500),
           ap(bssid="AA:00:00:00:00:02", channel=6, beacons=10),
           ap(bssid="AA:00:00:00:00:03", channel=11, beacons=200)]
    report = wf.analyze_channels(aps)
    assert report["recommendation"]["channel"] == 6


def test_analyze_channels_empty_and_note():
    report = wf.analyze_channels([])
    assert report["channels"] == []
    assert report["recommendation"]["channel"] is None
    assert "not airtime" in report["note"]


# ── rogue ────────────────────────────────────────────────────────────


def test_rogue_multiple_bssids_and_security_variants():
    aps = [ap(bssid="AA:00:00:00:00:01", security="WPA2"),
           ap(bssid="AA:00:00:00:00:02", security="Open")]
    report = wf.analyze_rogue(aps)
    issues = {finding["issue"] for finding in report["findings"]}
    assert "multiple BSSIDs" in issues
    assert "security varies across BSSIDs" in issues
    assert report["risk"] >= 1


def test_rogue_unknown_vendor_warns():
    report = wf.analyze_rogue([ap(vendor="")])
    assert any(finding["issue"] == "unknown vendor OUI" for finding in report["findings"])


def test_rogue_known_ap_list_flags_new_bssid():
    report = wf.analyze_rogue([ap(bssid="AA:00:00:00:00:99")],
                              known_aps={"HomeNet": ["AA:00:00:00:00:01"]})
    assert report["risk"] >= 1
    assert any("not in the known list" in finding["issue"]
               for finding in report["findings"])


def test_rogue_ignores_hidden_and_clean_case():
    assert wf.analyze_rogue([ap(ssid="<hidden>")])["findings"] == []
    clean = wf.analyze_rogue([ap(bssid="AA:00:00:00:00:01")],
                             known_aps={"HomeNet": ["AA:00:00:00:00:01"]})
    assert clean["risk"] == 0


def test_known_ap_config_roundtrip(tmp_path):
    path = tmp_path / "known-ap.yaml"
    path.write_text("networks:\n  HomeNet:\n    - aa:bb:cc:dd:ee:01\n", encoding="utf-8")
    loaded = wf.load_known_aps(path)
    assert loaded == {"HomeNet": ["AA:BB:CC:DD:EE:01"]}


# ── heatmap ──────────────────────────────────────────────────────────


def test_heatmap_sample_and_summary(tmp_path):
    path = tmp_path / "heatmap.yaml"
    assert wf.add_heatmap_sample("kitchen", survey(), path=path) == 1
    wf.add_heatmap_sample("kitchen", survey([ap(rssi=-70)]), path=path)
    summary = wf.heatmap_summary(path=path)
    row = summary["rows"][0]
    assert row["place"] == "kitchen"
    assert row["aps"] == 2
    assert row["min_rssi"] == -70
    assert row["max_rssi"] == -45
    assert row["bar"]


def test_heatmap_requires_label(tmp_path):
    with pytest.raises(UsageError):
        wf.add_heatmap_sample("", survey(), path=tmp_path / "x.yaml")


def test_signal_bar_scales():
    assert wf.signal_bar(-90) == "░" * 10
    assert wf.signal_bar(-30) == "█" * 10
    assert wf.signal_bar("bad") == "░" * 10


def test_heatmap_csv_export(tmp_path):
    path = tmp_path / "heatmap.yaml"
    wf.add_heatmap_sample("office", survey(), path=path)
    target = tmp_path / "out.csv"
    wf.heatmap_csv(wf.heatmap_summary(path=path)["rows"], target)
    with target.open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["place"] == "office"


# ── analytics ────────────────────────────────────────────────────────


def test_analytics_counts_and_no_macs():
    payload = survey(
        [ap(vendor="A", band="2.4GHz", security="WPA2"),
         ap(bssid="AA:00:00:00:00:02", vendor="B", band="5GHz", security="Open")],
        [station(probes=["A", "B"]), station(mac="AA:00:00:00:00:03", bssid="")])
    report = wf.analytics(payload)
    assert report["access_points"] == 2
    assert report["stations"] == 2
    assert report["probe_requests"] == 2
    assert report["associated"] == 1
    assert report["unassociated"] == 1
    assert "mac" not in json.dumps(report).lower()


def test_analytics_dwell_buckets():
    payload = survey(stations=[station(first="2026-10-22 10:00:00",
                                       last="2026-10-22 10:00:05"),
                               station(mac="AA:00:00:00:00:04",
                                       first="2026-10-22 10:00:00",
                                       last="2026-10-22 10:10:00")])
    dwell = wf.analytics(payload)["dwell"]
    assert dwell["<10s"] == 1
    assert dwell[">=5m"] == 1


# ── WIDS ─────────────────────────────────────────────────────────────


def _frame(subtype: int, ssid: str = "", bssid: str = "AA:BB:CC:DD:EE:01") -> dict:
    return {"subtype": subtype, "ssid": ssid, "bssid": bssid, "sa": bssid}


def test_wids_counts_and_rates():
    frames = [_frame(12) for _ in range(5)] + [_frame(10) for _ in range(2)]
    report = wf.analyze_wids(frames, capture_seconds=10)
    assert report["counts"]["deauth"] == 5
    assert report["counts"]["disassoc"] == 2
    assert report["rates"]["deauth_per_second"] == 0.5


def test_wids_multiple_bssids_for_same_ssid():
    frames = [_frame(8, "Home", "AA:00:00:00:00:01"),
              _frame(8, "Home", "AA:00:00:00:00:02")]
    report = wf.analyze_wids(frames, capture_seconds=10)
    assert any(finding["id"] == "multiple_bssids" for finding in report["findings"])


def test_wids_known_bssids_are_not_risk():
    frames = [_frame(8, "Home", "AA:00:00:00:00:01"),
              _frame(8, "Home", "AA:00:00:00:00:02")]
    report = wf.analyze_wids(frames, known_aps={"Home": ["AA:00:00:00:00:01",
                                                        "AA:00:00:00:00:02"]})
    finding = next(finding for finding in report["findings"]
                   if finding["id"] == "multiple_bssids")
    assert finding["severity"] == "info"


def test_wids_empty_and_passive_note():
    report = wf.analyze_wids([])
    assert report["findings"] == []
    assert "passive receive only" in report["note"]


# ── history ──────────────────────────────────────────────────────────


def test_history_append_and_trends(tmp_path):
    store = wf.HistoryStore(tmp_path / "history.sqlite3")
    survey_id = store.append_survey(survey())
    assert survey_id > 0
    rows = store.trends(ssid="HomeNet")
    assert len(rows) == 1
    assert rows[0]["ssid"] == "HomeNet"
    assert rows[0]["rssi"] == -45
    store.close()


def test_history_limit_and_ssid_filter(tmp_path):
    store = wf.HistoryStore(tmp_path / "history.sqlite3")
    for index in range(5):
        payload = survey([ap(ssid="HomeNet" if index % 2 else "Other")])
        store.append_survey(payload)
    assert len(store.trends(ssid="Other", limit=2)) == 2
    assert len(store.trends(limit=10)) == 5
    store.close()


def test_history_prune(tmp_path):
    store = wf.HistoryStore(tmp_path / "history.sqlite3")
    store.connection.execute(
        "INSERT INTO surveys(captured_at, backend, band, seconds, access_points,"
        " stations) VALUES ('2000-01-01T00:00:00+00:00','vm','abg',30,0,0)")
    store.connection.commit()
    # A survey from NOW: the fixture's fixed date crossed the 30-day cutoff on
    # 2026-11-21, after which this test pruned both rows.
    from datetime import datetime, timezone
    recent = {**survey(), "captured_at": datetime.now(timezone.utc).isoformat()}
    store.append_survey(recent)
    assert store.prune(days=30) == 1
    assert len(store.trends()) == 1
    store.close()


def test_history_schema_tables(tmp_path):
    store = wf.HistoryStore(tmp_path / "history.sqlite3")
    names = {row[0] for row in store.connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"surveys", "aps"} <= names
    store.close()


def test_record_survey_is_quiet_on_failure(monkeypatch):
    monkeypatch.setattr(wf, "HistoryStore", lambda: (_ for _ in ()).throw(OSError("x")))
    assert wf.record_survey(survey()) == 0


# ── capture / band boundaries ────────────────────────────────────────


def test_validate_band_rejects_6ghz_honestly():
    with pytest.raises(NotConfigured) as excinfo:
        wf.validate_band("6")
    assert "6 GHz" in str(excinfo.value)
    assert "MT7610U" in excinfo.value.hint


def test_validate_band_rejects_junk():
    with pytest.raises(UsageError):
        wf.validate_band("abgx")


def test_bundle_script_contains_formats_and_safety():
    script = wf.build_bundle_script(seconds=15, band="bg", iface="wlan0",
                                    root="/tmp/navig-capture")
    assert "pcap,csv,netxml" in script
    assert "airodump-ng" in script
    assert "DURATION=15" in script
    assert "sudo_run timeout" in script
    assert "deauth" not in script.lower()
    assert "result.pcap" in script


def test_capture_bundle_writes_files_atomically(tmp_path, monkeypatch):
    monkeypatch.setattr(wf, "_resolve_backend", lambda backend, config=None: "local")
    monkeypatch.setattr(wf, "_local_bundle", lambda s, b, c, r: {
        "csv": b"BSSID\n", "pcap": b"\xd4\xc3", "netxml": b"<xml/>"})
    result = wf.capture_bundle(seconds=5, band="bg", out_dir=tmp_path / "cap")
    assert result["ok"] is True
    assert Path(result["files"]["pcap"]).read_bytes() == b"\xd4\xc3"
    assert Path(result["dir"]).is_dir()


def test_capture_bundle_failure_cleans_staging(tmp_path, monkeypatch):
    monkeypatch.setattr(wf, "_resolve_backend", lambda backend, config=None: "local")

    def broken(*args, **kwargs):
        raise ProviderError("capture failed")

    monkeypatch.setattr(wf, "_local_bundle", broken)
    with pytest.raises(ProviderError):
        wf.capture_bundle(seconds=5, band="bg", out_dir=tmp_path / "cap")
    assert not (tmp_path / "cap").exists()


def test_read_capture_requires_files(tmp_path):
    with pytest.raises(ProviderError):
        wf.read_capture_csv({"files": {}})
    with pytest.raises(ProviderError):
        wf.read_capture_pcap({"files": {}})
