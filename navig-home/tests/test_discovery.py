"""Discovery parsers and orchestration — every probe is faked, nothing touches a socket."""

from __future__ import annotations

import struct

import pytest

from navig_home import discovery as D
from navig_home.errors import HomeError

WINDOWS_ARP = """
Interface: 192.0.2.18 --- 0x5
  Internet Address      Physical Address      Type
  192.0.2.1           58-1d-d8-5a-7c-20     dynamic
  192.0.2.12          40-a9-cf-e8-34-d4     dynamic
  192.0.2.255         ff-ff-ff-ff-ff-ff     static
  224.0.0.251           01-00-5e-00-00-fb     static
"""

LINUX_ARP = """
? (192.0.2.1) at 58:1d:d8:5a:7c:20 [ether] on eth0
? (192.0.2.22) at 84:47:09:71:9c:27 [ether] on eth0
? (192.0.2.99) at <incomplete> on eth0
"""


def test_windows_arp_parses_real_rows_and_skips_multicast():
    entries = D.parse_arp(WINDOWS_ARP)
    assert [entry.ip for entry in entries] == ["192.0.2.1", "192.0.2.12"]
    assert entries[0].mac == "58:1D:D8:5A:7C:20"
    assert entries[0].interface == "192.0.2.18"


def test_linux_arp_parses_and_skips_incomplete_entries():
    entries = D.parse_arp(LINUX_ARP)
    assert [entry.ip for entry in entries] == ["192.0.2.1", "192.0.2.22"]
    assert entries[1].interface == "eth0"


def test_bsd_arp_order_is_tolerated():
    text = "? (10.0.0.5) at aa:bb:cc:dd:ee:ff on en0 ifscope [ethernet]"
    entries = D.parse_arp(text)
    assert entries[0].mac == "AA:BB:CC:DD:EE:FF"
    assert entries[0].interface == "en0"


def test_normalize_mac_rejects_non_macs():
    assert D.normalize_mac("58-1d-d8-5a-7c-20") == "58:1D:D8:5A:7C:20"
    assert D.normalize_mac("nope") == ""


def test_oui_lookup_uses_the_builtin_table():
    assert "Western Digital" in D.vendor_for("00:90:a9:ea:53:ef")
    assert "Sagemcom" in D.vendor_for("58:1D:D8:5A:7C:20")


def test_a_randomized_mac_is_labelled_not_guessed():
    assert D.vendor_for("82:C4:78:B6:04:CD") == "private (randomized MAC)"
    assert D.vendor_for("") == ""


def test_nmap_mac_prefixes_file_extends_the_table(tmp_path):
    prefixes = tmp_path / "nmap-mac-prefixes"
    prefixes.write_text("# comment\nDEADBE Acme Home Devices\n", encoding="utf-8")
    table = D.load_oui(extra_path=str(prefixes))
    assert table["DEADBE"] == "Acme Home Devices"
    assert D.vendor_for("de:ad:be:00:00:01", table) == "Acme Home Devices"


def test_parse_subnet_sweeps_a_24_and_refuses_a_huge_range():
    hosts = D.parse_subnet("192.0.2.0/24")
    assert len(hosts) == 254
    assert hosts[0] == "192.0.2.1"
    assert hosts[-1] == "192.0.2.254"
    with pytest.raises(HomeError) as excinfo:
        D.parse_subnet("10.0.0.0/8")
    assert "too large" in str(excinfo.value)


def test_parse_subnet_accepts_a_single_address():
    assert D.parse_subnet("192.0.2.34") == ["192.0.2.34"]


def test_parse_subnet_rejects_garbage():
    with pytest.raises(HomeError) as excinfo:
        D.parse_subnet("not-a-network")
    assert "--subnet" in excinfo.value.hint


def test_default_subnet_follows_the_primary_interface(monkeypatch):
    monkeypatch.setattr(D, "primary_local_ip", lambda: "192.0.2.18")
    assert D.default_subnet() == "192.0.2.0/24"
    monkeypatch.setattr(D, "primary_local_ip", lambda: "")
    assert D.default_subnet() == ""


def test_ping_uses_one_platform_appropriate_packet(monkeypatch):
    seen = {}

    class Result:
        returncode = 0
        stdout = ""

    def fake_run(command, timeout):
        seen["command"] = command
        return Result()

    monkeypatch.setattr(D, "_run", fake_run)
    assert D.ping("192.0.2.9", timeout_ms=200) is True
    command = seen["command"]
    assert command[0] == "ping"
    assert any(flag in command for flag in ("-n", "-c"))
    assert command[-1] == "192.0.2.9"


def test_tcp_probe_closes_its_socket(monkeypatch):
    closed = {}

    class FakeSocket:
        def settimeout(self, value):
            self.timeout = value

        def connect_ex(self, address):
            self.address = address
            return 0

        def close(self):
            closed["yes"] = True

    monkeypatch.setattr(D.socket, "socket", lambda *args, **kwargs: FakeSocket())
    assert D.tcp_open("192.0.2.9", 8123) is True
    assert closed["yes"] is True


def test_ssdp_request_is_a_well_formed_msearch():
    request = D.build_ssdp_request("ssdp:all").decode("ascii")
    assert request.startswith("M-SEARCH * HTTP/1.1")
    assert "HOST: 239.255.255.250:1900" in request
    assert 'MAN: "ssdp:discover"' in request
    assert "ST: ssdp:all" in request


def test_ssdp_response_headers_are_parsed_and_classified():
    raw = (
        "HTTP/1.1 200 OK\r\n"
        "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n"
        "SERVER: Sagemcom / 1.0 UPnP/1.1\r\n"
        "LOCATION: http://192.0.2.1:5000/rootDesc.xml\r\n\r\n"
    ).encode()
    parsed = D.parse_ssdp_response(raw)
    assert parsed["st"].startswith("urn:schemas-upnp-org:device:InternetGateway")
    assert parsed["server"].startswith("Sagemcom")
    kind, provider, detail = D.classify_ssdp(parsed)
    assert kind == "other"
    assert provider == ""
    assert "router" in detail


def test_a_non_ssdp_datagram_is_rejected():
    with pytest.raises(HomeError):
        D.parse_ssdp_response(b"hello")


def test_mdns_query_encodes_names_and_question_count():
    packet = D.build_mdns_query(["_googlecast._tcp.local", "_hap._tcp.local"])
    ident, flags, questions = struct.unpack("!HHH", packet[:6])
    assert ident == 0
    assert flags == 0
    assert questions == 2
    assert D.encode_dns_name("_hap._tcp.local") in packet


def test_dns_names_follow_compression_pointers():
    data = D.encode_dns_name("_googlecast._tcp.local") + b"\xc0\x00"
    name, offset = D.parse_dns_name(data, 0)
    assert name == "_googlecast._tcp.local"
    assert offset == len(data) - 2
    pointed, pointer_end = D.parse_dns_name(data, len(data) - 2)
    assert pointed == "_googlecast._tcp.local"
    assert pointer_end == len(data)


def _rr(name: bytes, rtype: int, rdata: bytes) -> bytes:
    return name + struct.pack("!HHIH", rtype, 1, 120, len(rdata)) + rdata


def test_mdns_response_parses_a_srv_txt_and_a_record():
    instance = D.encode_dns_name("Living Room._googlecast._tcp.local")
    target = D.encode_dns_name("cast.local")
    packet = (
        struct.pack("!HHHHHH", 0, 0x8400, 0, 3, 0, 0)
        + _rr(instance, 33, struct.pack("!HHH", 0, 0, 8009) + target)
        + _rr(instance, 16, b"\x0cmd=Chromecast")
        + _rr(target, 1, bytes([192, 0, 2, 12]))
    )
    records = D.parse_mdns_response(packet)
    kinds = {record["type"] for record in records}
    assert kinds == {33, 16, 1}
    services = D.mdns_host_map(records)
    assert services["192.0.2.12"][0]["service"] == "_googlecast._tcp"
    assert services["192.0.2.12"][0]["instance"] == "Living Room"
    assert services["192.0.2.12"][0]["port"] == 8009


def test_mdns_classification_prefers_a_known_service():
    kind, _provider, detail = D.classify_mdns([{"service": "_androidtvremote2._tcp"}])
    assert kind == "media"
    assert "Android TV" in detail


def test_port_signals_classify_a_host():
    host = D.Host(ip="192.0.2.8", online=True)
    D.add_service(host, D.Service(name="home-assistant", port=8123, protocol="tcp"))
    D.classify_host(host)
    assert host.protocol == "ha"

    govee_host = D.Host(ip="192.0.2.9", online=True)
    D.add_service(govee_host, D.Service(name="govee", protocol="govee"))
    D.classify_host(govee_host)
    assert (govee_host.kind, govee_host.protocol) == ("light", "govee")


def test_govee_lan_reply_is_parsed():
    import json

    reply = json.dumps({"msg": {"cmd": "scan", "data": {
        "ip": "192.0.2.10", "sku": "H6159", "device": "AB:CD:EF"}}}).encode()
    parsed = D.govee_provider.parse_lan_response(reply)
    assert parsed == {"ip": "192.0.2.10", "sku": "H6159", "device": "AB:CD:EF",
                      "name": "AB:CD:EF"}
    assert D.govee_provider.parse_lan_response(b"not json") is None


def test_scan_merges_every_source_and_survives_failing_probes(monkeypatch):
    arp = [D.ArpEntry(ip="192.0.2.1", mac="58:1D:D8:5A:7C:20")]
    monkeypatch.setattr(D, "read_arp", lambda: arp)
    monkeypatch.setattr(D, "local_ipv4_addresses", lambda: ["192.0.2.2"])
    monkeypatch.setattr(D, "ping_sweep", lambda hosts, timeout_ms=0: ["192.0.2.2"])
    monkeypatch.setattr(D, "load_oui", lambda: D.OUI_VENDORS)

    def fake_probe_ports(ip, ports, timeout=0.0):
        if ip == "192.0.2.1":
            return [8123]
        raise OSError("probe blocked")

    monkeypatch.setattr(D, "probe_ports", fake_probe_ports)
    monkeypatch.setattr(D, "ssdp_scan", lambda timeout=0.0, target="", source="": [
        {"ip": "192.0.2.3", "st": "urn:schemas-upnp-org:device:MediaRenderer:1",
         "server": "Media", "usn": "", "location": ""}])
    monkeypatch.setattr(D, "mdns_scan", lambda timeout=0.0, queries=(), source="": [
        {"name": "tv._androidtvremote2._tcp.local", "type": 33,
         "target": "tv.local", "port": 6466},
        {"name": "tv.local", "type": 1, "ip": "192.0.2.4"},
    ])
    monkeypatch.setattr(D, "govee_probe", lambda timeout=0.0, source="": [
        {"ip": "192.0.2.5", "sku": "H6159", "device": "AB:CD", "name": "Desk"}])
    monkeypatch.setattr(D, "wiz_probe", lambda ips: {})

    hosts = D.scan("192.0.2.0/29")
    by_ip = {host.ip: host for host in hosts}
    assert sorted(by_ip) == ["192.0.2.1", "192.0.2.2", "192.0.2.3", "192.0.2.4", "192.0.2.5"]
    assert by_ip["192.0.2.1"].protocol == "ha"
    assert by_ip["192.0.2.2"].evidence == ["this machine"]
    assert by_ip["192.0.2.3"].kind == "media"
    assert by_ip["192.0.2.4"].kind == "media"
    assert by_ip["192.0.2.5"].protocol == "govee"
    assert "Govee LAN: Desk" in by_ip["192.0.2.5"].evidence
    summary = D.summarize(hosts)
    assert summary["hosts"] == 5
    assert summary["iot_candidates"] == 2  # the HA host and the Govee lamp


IP_ADDR = """1: lo    inet 127.0.0.1/8 scope host lo
2: eno1    inet 192.0.2.22/24 metric 100 brd 192.0.2.255 scope global dynamic eno1
3: enp3s0    inet 198.51.100.1/30 brd 198.51.100.3 scope global enp3s0
5: tailscale0    inet 100.64.0.5/32 scope global tailscale0
7: docker0    inet 172.16.0.1/16 brd 172.31.255.255 scope global docker0
9: guest0    inet 10.0.0.42/24 scope global guest0
"""


def test_home_networks_leave_out_containers_vpns_and_links(monkeypatch):
    monkeypatch.setattr(D, "linux_interfaces", lambda: D.parse_ip_addr(IP_ADDR))
    assert D.local_subnets() == ["192.0.2.0/24", "10.0.0.0/24"]
    assert "10.0.0.42" in D.local_ipv4_addresses()


def test_questions_leave_by_the_network_being_scanned(monkeypatch):
    monkeypatch.setattr(D, "linux_interfaces", lambda: D.parse_ip_addr(IP_ADDR))
    monkeypatch.setattr(D, "primary_local_ip", lambda: "192.0.2.22")
    assert D.source_for(D.parse_subnet("10.0.0.0/24")) == "10.0.0.42"
    assert D.source_for(D.parse_subnet("192.0.2.0/24")) == ""


def test_wiz_answer():
    import json

    good = json.dumps({"method": "getSystemConfig", "env": "pro", "result": {
        "mac": "a8bb50000001", "moduleName": "ESP01_SHRGB1C_31"}}).encode()
    assert D.parse_wiz(good) == {"mac": "A8:BB:50:00:00:01", "model": "ESP01_SHRGB1C_31"}
    assert D.parse_wiz(b'{"error": {"code": -32600}}') is None
    assert D.parse_wiz(b"[]") is None and D.parse_wiz(b"noise") is None


def test_tuya_announcement_in_the_clear_and_unreadable():
    clear = b"\0" * 20 + b'{"gwId": "bf01", "version": "3.1"}' + b"\0" * 8
    assert D.parse_tuya(clear) == {"dev_id": "bf01", "version": "3.1"}
    assert D.parse_tuya(b"\0" * 60) == {"dev_id": "", "version": ""}
