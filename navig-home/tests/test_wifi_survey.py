"""Passive Wi-Fi survey: CSV parsing, privacy, adapters, script and VM plumbing.

All fixtures are synthetic; no network, no VM. The live Kali VM is exercised by hand
(and by nothing in this suite).
"""

from __future__ import annotations

import csv
import io
import json
from types import SimpleNamespace

import pytest

from navig_home import wifi_survey as ws
from navig_home.errors import NotConfigured, UsageError

AP_HEADER_FIELDS = ["BSSID", "First time seen", "Last time seen", "channel", "Speed",
                     "Privacy", "Cipher", "Authentication", "Power", "# beacons", "# IV",
                     "LAN IP", "ID-length", "ESSID", "Key"]
STATION_HEADER_FIELDS = ["Station MAC", "First time seen", "Last time seen", "Power",
                         "# packets", "BSSID", "Probed ESSIDs"]


def _csv_text(header, rows):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue()


AP_BLOCK = _csv_text(AP_HEADER_FIELDS, [
    ["58:1D:D8:5A:7C:20", "2026-10-21 20:00:00", "2026-10-21 20:00:30", "6", "130",
     "WPA2", "CCMP", "PSK", "-45", "120", "0", "0.0.0.0", "7", "HomeNet", ""],
    ["00:90:A9:EA:53:EF", "2026-10-21 20:00:01", "2026-10-21 20:00:31", "36", "866",
     "WPA2 WPA3", "CCMP", "SAE", "-67", "42", "0", "", "12", "Cafe, Guest", ""],
    ["00:11:22:33:44:55", "2026-10-21 20:00:02", "2026-10-21 20:00:32", "11", "54",
     "OPN", "", "", "-80", "3", "0", "", "0", "", ""],
    ["00:11:22:33:44:66", "2026-10-21 20:00:03", "2026-10-21 20:00:33", "44", "130",
     "WEP", "WEP", "", "-70", "9", "100", "", "5", "OldAP", ""],
    ["not-a-mac", "x", "x", "6", "1", "OPN", "", "", "-50", "1", "0", "", "1", "Bad", ""],
    ["00:11:22:33:44:77", "x", "x", "0", "1", "OPN", "", "", "-50", "1", "0", "", "1",
     "NoChannel", ""],
    ["00:11:22:33:44:88", "x", "x", "1", "1", "OPN", "", "", "-1", "0", "0", "", "6",
     "Ghost", ""],
])

STATION_BLOCK = _csv_text(STATION_HEADER_FIELDS, [
    ["AA:BB:CC:DD:EE:01", "2026-10-21 20:00:00", "2026-10-21 20:00:10", "-55", "12",
     "58:1D:D8:5A:7C:20", "HomeNet"],
    ["AA:BB:CC:DD:EE:02", "2026-10-21 20:00:01", "2026-10-21 20:00:11", "-66", "3",
     "(not associated)", "HomeNet, Cafe Guest"],
    ["zz:zz:zz:zz:zz:zz", "x", "x", "-90", "1", "", ""],
])

CAPTURE = AP_BLOCK + "\n" + STATION_BLOCK


def _run_fake(**kwargs):
    defaults = {"returncode": 0, "stdout": "", "stderr": ""}
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


# ── CSV parsing ──────────────────────────────────────────────────────────


def test_split_sections_separates_aps_and_stations():
    aps, stations = ws._split_sections(CAPTURE)
    assert len(aps) == 7
    assert len(stations) == 3


def test_parse_access_points_returns_the_real_aps():
    aps = ws.parse_access_points(CAPTURE)
    assert len(aps) == 4
    assert {ap["ssid"] for ap in aps} == {"HomeNet", "Cafe, Guest", "<hidden>", "OldAP"}


def test_parse_access_points_fields():
    home = next(ap for ap in ws.parse_access_points(CAPTURE) if ap["ssid"] == "HomeNet")
    assert home["bssid"] == "58:1D:D8:5A:7C:20"
    assert home["channel"] == 6
    assert home["band"] == "2.4GHz"
    assert home["rssi"] == -45
    assert home["security"] == "WPA2"
    assert home["cipher"] == "CCMP"
    assert home["beacons"] == 120
    assert home["hidden"] is False
    assert "Sagemcom" in home["vendor"]


def test_parse_access_points_keeps_a_quoted_ssid_with_a_comma():
    cafe = next(ap for ap in ws.parse_access_points(CAPTURE) if ap["ssid"] == "Cafe, Guest")
    assert cafe["channel"] == 36
    assert cafe["band"] == "5GHz"
    assert cafe["security"] == "WPA3/WPA2 SAE"


def test_parse_access_points_marks_hidden_and_open():
    aps = {ap["ssid"]: ap for ap in ws.parse_access_points(CAPTURE)}
    assert aps["<hidden>"]["hidden"] is True
    assert aps["<hidden>"]["security"] == "Open"


def test_parse_access_points_reads_wep():
    aps = {ap["ssid"]: ap for ap in ws.parse_access_points(CAPTURE)}
    assert aps["OldAP"]["security"] == "WEP"


def test_parse_access_points_skips_malformed_rows():
    aps = ws.parse_access_points(CAPTURE)
    assert all(ap["bssid"] != "not-a-mac" for ap in aps)


def test_parse_access_points_skips_zero_channel_and_unmeasured_rows():
    aps = ws.parse_access_points(CAPTURE)
    assert "NoChannel" not in {ap["ssid"] for ap in aps}
    assert "Ghost" not in {ap["ssid"] for ap in aps}


def test_parse_access_points_sorts_by_signal_then_bssid():
    aps = ws.parse_access_points(CAPTURE)
    assert [ap["rssi"] for ap in aps] == sorted((ap["rssi"] for ap in aps), reverse=True)


def test_parse_access_points_handles_bom_and_crlf():
    text = "\ufeff" + CAPTURE.replace("\n", "\r\n")
    assert len(ws.parse_access_points(text)) == 4


def test_parse_access_points_empty_input():
    assert ws.parse_access_points("") == []
    assert ws.parse_access_points("BSSID, x\n\n") == []


def test_parse_stations_fields():
    stations = ws.parse_stations(CAPTURE)
    assert len(stations) == 2
    first = stations[0]
    assert first["mac"] == "AA:BB:CC:DD:EE:01"
    assert first["rssi"] == -55
    assert first["packets"] == 12
    assert first["associated_bssid"] == "58:1D:D8:5A:7C:20"
    assert first["probed_ssids"] == ["HomeNet"]


def test_parse_stations_splits_multiple_probed_ssids():
    second = ws.parse_stations(CAPTURE)[1]
    assert second["probed_ssids"] == ["HomeNet", "Cafe Guest"]
    assert second["associated_bssid"] == ""


def test_parse_stations_skips_invalid_mac():
    assert all(station["mac"].count(":") == 5 for station in ws.parse_stations(CAPTURE))


# ── security / channel mapping ─────────────────────────────────────────


@pytest.mark.parametrize(("privacy", "cipher", "auth", "expected"), [
    ("OPN", "", "", "Open"),
    ("", "", "", "Open"),
    ("WEP", "WEP", "", "WEP"),
    ("WPA2", "CCMP", "PSK", "WPA2"),
    ("WPA", "TKIP", "PSK", "WPA"),
    ("WPA3", "CCMP", "SAE", "WPA3 SAE"),
    ("WPA2 WPA3", "CCMP", "SAE", "WPA3/WPA2 SAE"),
    ("WPA2", "CCMP", "MGT", "WPA2 Enterprise"),
    ("WPA2 Enterprise", "", "", "WPA2 Enterprise"),
])
def test_security_label(privacy, cipher, auth, expected):
    assert ws.security_label(privacy, cipher, auth) == expected


@pytest.mark.parametrize(("channel", "band"), [
    (1, "2.4GHz"), (6, "2.4GHz"), (14, "2.4GHz"),
    (32, "5GHz"), (36, "5GHz"), (149, "5GHz"), (177, "5GHz"),
    (0, ""), (233, "6GHz"),
])
def test_band_for_channel(channel, band):
    assert ws.band_for_channel(channel) == band


# ── validation ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("seconds", [1, 4, 601, "x", None])
def test_validate_seconds_rejects(seconds):
    with pytest.raises(UsageError):
        ws.validate_seconds(seconds)


def test_validate_seconds_accepts_bounds():
    assert ws.validate_seconds(5) == 5
    assert ws.validate_seconds("30") == 30
    assert ws.validate_seconds(600) == 600


@pytest.mark.parametrize("band", ["x", "abc", "", "6", "a6b"])
def test_validate_band_rejects(band):
    with pytest.raises(UsageError):
        ws.validate_band(band)


@pytest.mark.parametrize("band", ["a", "b", "g", "abg", "BG"])
def test_validate_band_accepts(band):
    assert ws.validate_band(band) == band.lower()


# ── privacy ─────────────────────────────────────────────────────────────


def test_redact_mac_keeps_the_oui_and_hides_the_device():
    token = ws.redact_mac("AA:BB:CC:11:22:33", "run-salt")
    assert token.startswith("aa:bb:cc:")
    assert token.count(":") == 5
    assert token != "aa:bb:cc:11:22:33"
    assert "11" not in token.split(":")[3]


def test_redact_mac_is_stable_within_a_run_and_differs_across_runs():
    first = ws.redact_mac("AA:BB:CC:11:22:33", "salt-one")
    again = ws.redact_mac("AA:BB:CC:11:22:33", "salt-one")
    other = ws.redact_mac("AA:BB:CC:11:22:33", "salt-two")
    assert first == again
    assert first != other


def test_redact_mac_refuses_malformed_input():
    assert ws.redact_mac("nope", "salt") == "**:**:**:**:**:**"


def test_station_privacy_redacts_identifiers_and_hides_probes_by_default():
    stations = ws.parse_stations(CAPTURE)
    rows = ws.station_privacy(stations, identifiers=False, probes=False, salt="fixed")
    first = rows[0]
    assert first["mac"].startswith("aa:bb:cc:")
    assert first["mac"] != "AA:BB:CC:DD:EE:01"
    assert first["probed_ssids"] == []
    assert first["probed_count"] == 1
    assert first["probes_visible"] is False
    assert first["associated_bssid"] == "58:1D:D8:5A:7C:20"
    assert rows[0]["vendor"] == first["vendor"]


def test_station_privacy_full_identifiers_and_probes():
    rows = ws.station_privacy(ws.parse_stations(CAPTURE), identifiers=True,
                              probes=True)
    assert rows[0]["mac"] == "AA:BB:CC:DD:EE:01"
    assert rows[0]["probed_ssids"] == ["HomeNet"]
    assert rows[0]["probes_visible"] is True


def test_station_privacy_generates_a_fresh_salt_per_call():
    stations = ws.parse_stations(CAPTURE)
    first = ws.station_privacy(stations)[0]["mac"]
    second = ws.station_privacy(stations)[0]["mac"]
    assert first != second


def test_privacy_notice_names_the_flags():
    decision = ws.privacy_notice()
    assert "identifiers redacted" in decision
    assert "--identifiers" in decision
    assert "probed SSIDs hidden" in decision
    assert "--probes" in decision
    assert "identifiers visible" in ws.privacy_notice(identifiers=True)
    assert "probed SSIDs visible" in ws.privacy_notice(probes=True)


def test_safety_payload_marks_passive_and_privacy_modes():
    safe = ws.safety_payload()
    assert safe["passive_only"] is True
    assert safe["identifiers"] == "redacted"
    assert safe["probes"] is False
    full = ws.safety_payload(identifiers=True, probes=True)
    assert full["identifiers"] == "full"
    assert full["probes"] is True


# ── summary / vendor ───────────────────────────────────────────────────


def test_summarize_counts():
    aps = ws.parse_access_points(CAPTURE)
    stations = ws.parse_stations(CAPTURE)
    summary = ws.summarize(aps, stations)
    assert summary["access_points"] == 4
    assert summary["stations"] == 2
    assert summary["hidden"] == 1
    assert summary["open"] == 1
    assert summary["by_band"] == {"2.4GHz": 2, "5GHz": 2}
    assert summary["associated_stations"] == 1


def test_summarize_empty():
    summary = ws.summarize([], [])
    assert summary == {"access_points": 0, "stations": 0, "hidden": 0, "open": 0,
                       "by_band": {}, "by_security": {}, "associated_stations": 0}


def test_vendor_lookup_by_oui():
    assert "Western Digital" in ws.vendor_for("00:90:A9:EA:53:EF")
    assert "Sagemcom" in ws.vendor_for("58:1D:D8:5A:7C:20")
    assert ws.vendor_for("not-a-mac") == ""


# ── capture script (passive only) ──────────────────────────────────────


def test_capture_script_is_passive_and_bounded():
    script = ws.build_capture_script(seconds=30, band="abg", iface="wlan0",
                                     root="/tmp/navig-survey")
    assert "airodump-ng" in script
    assert "--output-format csv" in script
    assert "--write-interval 1" in script
    assert "timeout \"$DURATION\"" in script
    assert "DURATION=30" in script
    assert "BAND=\"abg\"" in script
    for forbidden in ("aireplay", "--deauth", "deauth", "injection", "handshake",
                      "airodump-ng --write", "mdk3", "mdk4"):
        assert forbidden not in script.lower()


def test_capture_script_sudo_and_cleanup_are_safe():
    script = ws.build_capture_script(seconds=5, band="bg", iface="wlan0")
    assert "sudo_run timeout" in script
    assert "sudo_run airmon-ng start" in script
    assert "cleanup()" in script
    assert "trap cleanup EXIT INT TERM" in script
    # The sudo password is read from a file that is deleted, never embedded.
    assert "read -r SUDO_PASS" in script
    assert "rm -f \"$DIR/.sudo\"" in script
    assert "result.csv" in script
    assert "run.out" not in script.split("cleanup()")[1].split("trap")[0]


def test_capture_script_sanitises_values():
    script = ws.build_capture_script(seconds=10, band="abg; rm -rf /",
                                     iface="wlan0; rm -rf /", root="/tmp/x;y")
    assert "rm -rf /" not in script
    assert "BAND=\"abg\"" in script


# ── adapters ────────────────────────────────────────────────────────────


def test_parse_ethtool_reads_driver():
    info = ws.parse_ethtool("driver: mt76x0u\nversion: 1.0\nfirmware-version: 0x1\n")
    assert info["driver"] == "mt76x0u"
    assert info["version"] == "1.0"


def test_parse_linux_adapters_marks_monitor_and_alfa():
    iw_text = "phy#0\n\tInterface wlan0mon\n\t\tifindex 4\n\t\ttype monitor\n\t\tchannel 6 (2437 MHz)\n"
    interfaces = ws.parse_linux_adapters(iw_text, {"wlan0mon": "driver: mt76x0u\n"})
    assert interfaces[0]["name"] == "wlan0mon"
    assert interfaces[0]["type"] == "monitor"
    assert interfaces[0]["driver"] == "mt76x0u"
    assert interfaces[0]["monitor"].startswith("supported")
    assert interfaces[0]["alfa"] is True


def test_parse_linux_adapters_managed_driver_note():
    iw_text = "phy#1\n\tInterface wlan0\n\t\ttype managed\n"
    interfaces = ws.parse_linux_adapters(iw_text, {"wlan0": "driver: iwlwifi\n"})
    assert interfaces[0]["monitor"].startswith("unknown")


def test_parse_windows_adapters_detects_the_alfa():
    payload = {
        "adapters": [{
            "Name": "Wi-Fi 2",
            "InterfaceDescription": "802.11ac Wireless LAN Card",
            "Status": "Up",
            "MacAddress": "AA-BB-CC-11-22-33",
            "DriverVersion": "1.2.3",
            "PnPDeviceID": r"USB\VID_0E8D&PID_7610\5&1234",
        }],
        "pnp": [{"FriendlyName": "802.11ac Wireless LAN Card", "Status": "OK",
                 "InstanceId": r"USB\VID_0E8D&PID_7610\5&1234"}],
    }
    rows = ws.parse_windows_adapters(json.dumps(payload))
    assert len(rows) == 1
    row = rows[0]
    assert row["name"] == "Wi-Fi 2"
    assert row["wireless"] is True
    assert row["alfa"] is True
    assert row["vid_pid"] == "0E8D:7610"
    assert "Kali VM" in row["monitor"]


def test_parse_windows_adapters_marks_ethernet_non_wireless():
    payload = {"adapters": [{"Name": "Ethernet", "InterfaceDescription": "Realtek",
                             "PnPDeviceID": r"PCI\VEN_10EC"}]}
    row = ws.parse_windows_adapters(json.dumps(payload))[0]
    assert row["wireless"] is False
    assert row["alfa"] is False


def test_parse_windows_adapters_tolerates_bad_json():
    assert ws.parse_windows_adapters("not json") == []


def test_adapters_routes_to_windows(monkeypatch):
    monkeypatch.setattr(ws, "on_windows", lambda: True)
    monkeypatch.setattr(ws, "windows_adapters", lambda runner=None: [{"name": "Wi-Fi"}])
    assert ws.adapters() == [{"name": "Wi-Fi"}]


def test_adapters_routes_to_linux(monkeypatch):
    monkeypatch.setattr(ws, "on_windows", lambda: False)
    monkeypatch.setattr(ws, "linux_adapters", lambda runner=None: [{"name": "wlan0"}])
    assert ws.adapters() == [{"name": "wlan0"}]


def test_linux_adapters_needs_iw(monkeypatch):
    monkeypatch.setattr(ws.shutil, "which", lambda name: None)
    with pytest.raises(NotConfigured) as excinfo:
        ws.linux_adapters()
    assert "iw" in str(excinfo.value)


# ── backend selection ──────────────────────────────────────────────────


def test_resolve_backend_auto_on_windows_is_vm(monkeypatch):
    monkeypatch.setattr(ws, "on_windows", lambda: True)
    monkeypatch.setattr(ws, "read_vm_config", lambda path=None: None)
    assert ws.resolve_backend("auto") == "vm"


def test_resolve_backend_auto_on_linux_is_local(monkeypatch):
    monkeypatch.setattr(ws, "on_windows", lambda: False)
    assert ws.resolve_backend("auto") == "local"


def test_resolve_backend_explicit_and_invalid(monkeypatch):
    assert ws.resolve_backend("vm") == "vm"
    assert ws.resolve_backend("local") == "local"
    with pytest.raises(UsageError):
        ws.resolve_backend("cloud")


def test_capture_csv_on_windows_without_vm_gives_the_boundary(monkeypatch):
    monkeypatch.setattr(ws, "on_windows", lambda: True)
    monkeypatch.setattr(ws, "read_vm_config", lambda path=None: None)
    with pytest.raises(NotConfigured) as excinfo:
        ws.capture_csv(30, "abg", backend="auto")
    assert "Kali VM" in str(excinfo.value)
    assert "vm config" in excinfo.value.hint


def test_capture_csv_backend_local_on_windows_refuses(monkeypatch):
    monkeypatch.setattr(ws, "on_windows", lambda: True)
    with pytest.raises(NotConfigured) as excinfo:
        ws.capture_csv(30, "abg", backend="local")
    assert "Windows cannot run a local" in str(excinfo.value)
