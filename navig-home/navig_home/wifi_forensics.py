"""Passive Wi-Fi forensics — capture, fingerprint, presence, channels, rogue APs, heatmap,
analytics, WIDS and history.

Everything here is **receive-only**. No deauthentication, injection, handshake capture or
countermeasures live in this module: it reads beacons/probes/data frames that the adapter
already hears and turns them into evidence with explicit confidence.

Privacy rules:

* known devices are stored as **salted hashes** only (``~/.navig/home/wifi-known.yaml``);
* tables and JSON show hashes/redacted identifiers by default (``--identifiers`` opt-in);
* the salt lives in ``~/.navig/home/wifi-salt`` (0600) and never leaves the host;
* capture artifacts contain raw MACs in pcap — the operator owns those captures and is
  told so in the README; reports do not print raw station MACs by default.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import yaml

from navig_home import paths, wifi_survey
from navig_home.errors import HomeError, NotConfigured, UsageError
from navig_home.providers.base import ProviderError

KNOWN_FILE = "wifi-known.yaml"
KNOWN_AP_FILE = "wifi-known-ap.yaml"
HEATMAP_FILE = "wifi-heatmap.yaml"
SALT_FILE = "wifi-salt"
HISTORY_FILE = "history.sqlite3"
CAPTURES_SUBDIR = "captures"
SCHEMA_VERSION = 1
PASSIVE_NOTE = ("passive receive only — observation and history, no deauthentication, "
                "injection or countermeasures")
BAND6_UNSUPPORTED = (
    "the Alfa AWUS036ACHM (MT7610U) and the Intel AX200 cannot tune 6 GHz; use a 6E "
    "adapter (e.g. Alfa AWUS036EAC / MediaTek MT7921AU) for band 6")
_VALID_BANDS = ("6", "a", "b", "g", "abg", "bg")

Runner = Callable[..., Any]


# ── paths / salt / hashes ──────────────────────────────────────────────


def captures_dir() -> Path:
    return paths.home_dir() / CAPTURES_SUBDIR


def capture_path(out_dir: str | Path | None = None) -> Path:
    if out_dir:
        return Path(out_dir).expanduser()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return captures_dir() / stamp


def salt_path() -> Path:
    return paths.home_dir() / SALT_FILE


def ensure_salt(path: Path | None = None) -> str:
    target = Path(path) if path is not None else salt_path()
    try:
        value = target.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, OSError):
        value = ""
    if value:
        return value
    target.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_hex(16)
    target.write_text(value, encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:  # pragma: no cover - Windows advisory
        pass
    return value


def device_hash(mac: str, *, salt: str | None = None) -> str:
    """Stable salted hash for a device MAC (never the MAC itself)."""
    value = re.sub(r"[^0-9A-F]", "", str(mac or "").upper())
    if len(value) != 12:
        raise UsageError(f"{mac!r} is not a MAC address")
    active_salt = salt if salt is not None else ensure_salt()
    return hashlib.sha256(f"{active_salt}:{value}".encode()).hexdigest()[:32]


def hash_prefix(hashed: str, length: int = 12) -> str:
    return str(hashed or "")[:length]


# ── known devices (hashes only) ────────────────────────────────────────


def known_path() -> Path:
    return paths.home_dir() / KNOWN_FILE


def load_known(path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else known_path()
    try:
        text = target.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return {"version": SCHEMA_VERSION, "devices": []}
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise HomeError(f"the known-device file is not valid YAML: {str(exc)[:160]}")
    if not isinstance(data, dict):
        return {"version": SCHEMA_VERSION, "devices": []}
    devices = data.get("devices")
    return {"version": SCHEMA_VERSION,
            "devices": devices if isinstance(devices, list) else []}


def save_known(data: dict[str, Any], path: Path | None = None) -> Path:
    target = Path(path) if path is not None else known_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:  # pragma: no cover - Windows advisory
        pass
    return target


def add_known(mac: str, label: str = "", *, path: Path | None = None) -> dict[str, Any]:
    hashed = device_hash(mac)
    data = load_known(path)
    for device in data["devices"]:
        if device.get("hash") == hashed:
            if label:
                device["label"] = label
            save_known(data, path)
            return {"hash": hashed, "label": device.get("label", ""), "updated": True}
    data["devices"].append({"hash": hashed, "label": label,
                            "added_at": datetime.now(timezone.utc).isoformat(
                                timespec="seconds")})
    save_known(data, path)
    return {"hash": hashed, "label": label, "updated": False}


def remove_known(identifier: str, *, path: Path | None = None) -> dict[str, Any]:
    data = load_known(path)
    wanted = str(identifier or "").strip()
    kept: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    for device in data["devices"]:
        if device.get("hash") == wanted or device.get("label") == wanted:
            removed.append(device)
        else:
            kept.append(device)
    if removed:
        data["devices"] = kept
        save_known(data, path)
    return {"removed": removed, "count": len(removed)}


def list_known(*, path: Path | None = None) -> list[dict[str, Any]]:
    return [{"hash": str(device.get("hash") or ""),
             "label": str(device.get("label") or ""),
             "added_at": str(device.get("added_at") or "")}
            for device in load_known(path)["devices"]]


# ── known APs (optional rogue baseline) ────────────────────────────────


def known_ap_path() -> Path:
    return paths.home_dir() / KNOWN_AP_FILE


def load_known_aps(path: Path | None = None) -> dict[str, list[str]]:
    target = Path(path) if path is not None else known_ap_path()
    try:
        text = target.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return {}
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise HomeError(f"the known-AP file is not valid YAML: {str(exc)[:160]}") from exc
    result: dict[str, list[str]] = {}
    if not isinstance(data, dict):
        return result
    networks = data.get("networks") if isinstance(data.get("networks"), dict) else data
    for ssid, bssids in networks.items():
        if isinstance(bssids, str):
            result[str(ssid)] = [bssids.upper()]
        elif isinstance(bssids, list):
            result[str(ssid)] = [str(value).upper() for value in bssids]
    return result


# ── tshark parsing / execution ─────────────────────────────────────────


def tshark_available() -> str:
    override = os.environ.get("NAVIG_TSHARK", "").strip()
    if override:
        return override
    return shutil.which("tshark") or ""


def _layers(packet: dict[str, Any]) -> dict[str, Any]:
    source = packet.get("_source") or packet
    layers = source.get("layers") if isinstance(source, dict) else None
    return layers if isinstance(layers, dict) else source


def _flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    values: dict[str, Any] = {}
    if isinstance(node, dict):
        for key, value in node.items():
            expanded = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, (dict, list)):
                values.update(_flatten(value, expanded))
            else:
                values.setdefault(expanded, value)
    elif isinstance(node, list):
        if all(not isinstance(item, (dict, list)) for item in node):
            values[prefix] = node
        else:
            for index, value in enumerate(node):
                if isinstance(value, (dict, list)):
                    values.update(_flatten(value, f"{prefix}[{index}]"))
                else:
                    values[f"{prefix}[{index}]"] = value
    return values


def _first(flat: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        wanted = key.lower()
        if key in flat and flat[key] not in (None, ""):
            return flat[key]
        for existing, value in flat.items():
            lowered = existing.lower()
            if (lowered == wanted or lowered.endswith("." + wanted)) \
                    and value not in (None, ""):
                return value
    return None


def _scalar(value: Any) -> Any:
    if isinstance(value, list):
        return value[0] if value else ""
    return value


def _as_bool(value: Any) -> bool:
    return str(_scalar(value) or "").strip().lower() not in ("", "0", "false", "no",
                                                             "none")


def parse_tshark_json(text: str) -> list[dict[str, Any]]:
    """Parse ``tshark -T json`` output into simple frame dicts (malformed frames skipped)."""
    try:
        data = json.loads(str(text or "[]"))
    except ValueError:
        return []
    packets = data.get("packets") if isinstance(data, dict) else data
    if not isinstance(packets, list):
        return []
    frames: list[dict[str, Any]] = []
    for packet in packets:
        if not isinstance(packet, dict):
            continue
        layers = _layers(packet)
        flat = _flatten(layers)
        sa = str(_scalar(_first(flat, "wlan.sa", "wlan.sa_resolved",
                                "wlan.addr", "wlan.ta")) or "").upper()
        bssid = str(_scalar(_first(flat, "wlan.bssid", "wlan.ra", "wlan.da")) or "").upper()
        ssid = str(_scalar(_first(flat, "wlan.ssid", "wlan.ssid_resolved",
                                  "wlan.mgt.ssid")) or "")
        if not ssid:
            for key, value in flat.items():
                if "ssid" in key.lower() and "probe" not in key.lower():
                    text_value = _scalar(value)
                    if text_value:
                        ssid = str(text_value)
                        break
        subtype = _int(_scalar(_first(flat, "wlan.fc.subtype",
                                      "wlan.fc.type_subtype")), -1)
        frame_type = _int(_scalar(_first(flat, "wlan.fc.type")), -1)
        rssi = _int(_scalar(_first(flat, "radiotap.dbm_antsignal",
                                   "wlan_radio.signal_dbm", "frame.signal")), -100)
        channel = _int(_scalar(_first(flat, "wlan_radio.channel",
                                      "radiotap.channel.channel")), 0)
        if not channel:
            frequency = _int(_scalar(_first(flat, "wlan_radio.frequency",
                                            "radiotap.channel.freq")), 0)
            if frequency:
                channel = channel_from_frequency(frequency)
        rates_raw = _first(flat, "wlan.supported_rates", "wlan.ext_supported_rates")
        rates = _rate_list(_scalar(rates_raw))
        vendor = str(_scalar(_first(flat, "wlan.tag.vendor.oui",
                                     "wlan.vendor_ie")) or "")
        probed = _probe_list(flat)
        frames.append({
            "sa": _mac(sa),
            "bssid": _mac(bssid),
            "ssid": ssid.strip(),
            "subtype": subtype,
            "type": frame_type,
            "rssi": rssi,
            "channel": channel,
            "supported_rates": rates,
            "ht": _as_bool(_first(flat, "wlan.ht.capabilities", "wlan.ht.mcs")),
            "vht": _as_bool(_first(flat, "wlan.vht.capabilities", "wlan.vht.mcs")),
            "he": _as_bool(_first(flat, "wlan.he.capabilities", "wlan.he.mcs")),
            "vendor": vendor[:80],
            "probed_ssids": probed,
            "security": str(_first(flat, "wlan.rsn", "wlan.wfa.ie.wpa") or ""),
        })
    return frames


def _rate_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if value is None:
        return []
    text = str(value)
    return [part for part in re.split(r"[, ]+", text) if part]


def _probe_list(flat: dict[str, Any]) -> list[str]:
    probes: list[str] = []
    for key, value in flat.items():
        lowered = key.lower()
        if "probe.ssid" not in lowered and not lowered.endswith(".ssid"):
            continue
        if isinstance(value, list):
            probes.extend(str(item) for item in value if item)
        elif isinstance(value, str) and value:
            probes.append(value)
        elif isinstance(value, dict):
            probes.extend(str(item) for item in value.values() if item)
    cleaned: list[str] = []
    for probe in probes:
        text = probe.strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


def _mac(value: str) -> str:
    digits = re.sub(r"[^0-9A-F]", "", str(value or "").upper())
    if len(digits) != 12:
        return ""
    return ":".join(digits[index:index + 2] for index in range(0, 12, 2))


def _int(value: Any, default: int = 0) -> int:
    text = str(value).strip()
    try:
        return int(text, 16) if text.lower().startswith("0x") else int(text)
    except (TypeError, ValueError):
        return default


def parse_tshark_fields(text: str, *, delimiter: str = "\t") -> list[dict[str, Any]]:
    """Parse ``tshark -T fields -e …`` rows (sa, bssid, type, subtype, ssid, rssi,
    rates, ht, vht, he, vendor, probes)."""
    frames: list[dict[str, Any]] = []
    for line in str(text or "").splitlines():
        if not line.strip():
            continue
        cells = [cell.strip() for cell in line.split(delimiter)]
        while len(cells) < 12:
            cells.append("")
        sa, bssid, frame_type, subtype, ssid, rssi = cells[:6]
        frames.append({
            "sa": _mac(sa), "bssid": _mac(bssid), "ssid": ssid,
            "type": _int(frame_type), "subtype": _int(subtype),
            "rssi": _int(rssi, -100),
            "supported_rates": _rate_list(cells[6]),
            "ht": _as_bool(cells[7]), "vht": _as_bool(cells[8]),
            "he": _as_bool(cells[9]), "vendor": cells[10],
            "probed_ssids": [part for part in cells[11].split(",") if part],
            "security": "",
        })
    return frames


def run_tshark_json(pcap: str | Path, *, backend: str = "auto",
                    config: Any = None, runner: Runner | None = None) -> str:
    """Run ``tshark -T json`` on a host pcap (locally, or in the Kali VM)."""
    pcap_path = Path(pcap).expanduser()
    if not pcap_path.exists():
        raise UsageError(f"pcap not found: {pcap_path}",
                         "create one with `navig home wifi capture`")
    resolved = wifi_survey.resolve_backend(backend, config)
    if resolved == "local":
        tshark = tshark_available()
        if not tshark:
            raise NotConfigured(
                "tshark is not installed on this host",
                "install it (`apt install tshark`, Kali has it) or use the VM: "
                "`navig home wifi fingerprint --backend vm --pcap <file>`")
        proc = (runner or wifi_survey._run)([tshark, "-r", str(pcap_path), "-T", "json"],
                                            timeout=120)
        if getattr(proc, "returncode", 1) != 0:
            raise ProviderError(
                f"tshark could not parse {pcap_path.name}: "
                f"{(getattr(proc, 'stderr', '') or '').strip()[:160]}",
                "check the capture is a real pcap")
        return str(getattr(proc, "stdout", "") or "")
    # VM backend: copy the pcap in, run tshark there, copy the JSON back.
    vm_survey = wifi_survey
    cfg = config or vm_survey.read_vm_config()
    if cfg is None:
        raise NotConfigured("no Wi-Fi VM is configured",
                            "run `navig home wifi vm config --vmx <path> --user kali`")
    status = vm_survey.vm_status(cfg, runner=runner)
    if not status["running"]:
        raise NotConfigured("the Wi-Fi VM is not running",
                            "start it with `navig home wifi vm start`")
    vm_survey.vm_password()
    run = runner or wifi_survey._run
    with tempfile.TemporaryDirectory(prefix="navig-tshark-") as temporary:
        host_dir = Path(temporary)
        guest_pcap = "/tmp/navig-forensics.pcap"
        guest_json = "/tmp/navig-forensics.json"
        script = host_dir / "tshark.sh"
        script.write_bytes(textwrap.dedent(f"""\
            #!/bin/bash
            exec > /tmp/navig-tshark.out 2>&1
            tshark -r {guest_pcap} -T json > {guest_json}
            """).encode("utf-8"))
        wifi_survey._copy_to_guest(cfg, pcap_path, guest_pcap, runner=run)
        guest_script = "/tmp/navig-tshark.sh"
        try:
            wifi_survey._copy_to_guest(cfg, script, guest_script, runner=run)
            wifi_survey._vmrun(["-gu", cfg.user, "-gp", vm_survey.vm_password(),
                                "runProgramInGuest", cfg.vmx, "/bin/bash",
                                guest_script], runner=run, timeout=120)
            out = host_dir / "result.json"
            wifi_survey._copy_from_guest(cfg, guest_json, out, runner=run)
            for guest in (guest_pcap, guest_json, guest_script):
                try:
                    wifi_survey._delete_guest(cfg, guest, runner=run)
                except HomeError:
                    pass
            if not out.exists():
                raise ProviderError("tshark produced no JSON in the VM",
                                    "install tshark in the VM: sudo apt install tshark")
            return out.read_text(encoding="utf-8", errors="replace")
        finally:
            try:
                wifi_survey._delete_guest(cfg, "/tmp/navig-tshark.out", runner=run)
            except HomeError:
                pass


# ── fingerprinting ────────────────────────────────────────────────────

_CAMERA_VENDORS = ("hikvision", "dahua", "axis", "reolink", "amcrest", "uniview")
_TV_VENDORS = ("samsung", "lg electronics", "sony", "vizio", "roku", "hisense", "tcl")
_PHONE_VENDORS = ("apple", "samsung", "xiaomi", "oneplus", "oppo", "vivo", "huawei")
_LAPTOP_VENDORS = ("intel", "lenovo", "dell", "hp ", "asus", "acer", "apple")


def _vendor_kind(vendor: str) -> str:
    text = str(vendor or "").lower()
    if any(word in text for word in _CAMERA_VENDORS):
        return "camera"
    if any(word in text for word in _TV_VENDORS):
        return "tv"
    if any(word in text for word in ("espressif", "tuya", "shelly", "sonoff",
                                     "realtek", "broadcom")):
        return "iot"
    return ""


def is_randomized_mac(mac: str) -> bool:
    digits = re.sub(r"[^0-9A-F]", "", str(mac or "").upper())
    if len(digits) != 12:
        return False
    return bool(int(digits[1], 16) & 0x2)


def classify_frame(frame: dict[str, Any], *, vendor: str = "") -> dict[str, Any]:
    """Classify one observed device from its frames/evidence (never a certainty)."""
    ssid = str(frame.get("ssid") or "")
    subtype = _int(frame.get("subtype"), -1)
    frame_type = _int(frame.get("type"), -1)
    ap = subtype in (5, 8) or (frame_type == 0 and subtype in (5, 8))
    random = is_randomized_mac(str(frame.get("sa") or ""))
    probes = frame.get("probed_ssids") or []
    vendor_kind = _vendor_kind(vendor)
    evidence: list[str] = []
    if ap:
        evidence.append("beacon/probe-response frame")
        if ssid:
            evidence.append(f"SSID {ssid}")
        return {"kind": "ap", "confidence": 0.95 if ssid else 0.7,
                "evidence": evidence}
    if frame.get("he"):
        evidence.append("HE (Wi-Fi 6) capabilities")
    if frame.get("vht"):
        evidence.append("VHT (802.11ac) capabilities")
    if frame.get("ht"):
        evidence.append("HT (802.11n) capabilities")
    if vendor_kind:
        evidence.append(f"vendor OUI: {vendor}")
        if vendor_kind in ("camera", "tv"):
            return {"kind": vendor_kind, "confidence": 0.8, "evidence": evidence}
    if random:
        evidence.append("locally administered (randomised) MAC")
    if len(probes) >= 3:
        evidence.append(f"{len(probes)} probed SSIDs")
    if random and len(probes) >= 3:
        return {"kind": "phone", "confidence": 0.7, "evidence": evidence}
    if random and probes:
        return {"kind": "iot", "confidence": 0.5, "evidence": evidence}
    if not random and (frame.get("ht") or frame.get("vht")) and len(probes) >= 1:
        return {"kind": "laptop", "confidence": 0.55, "evidence": evidence}
    if vendor_kind:
        return {"kind": vendor_kind, "confidence": 0.6, "evidence": evidence}
    if probes:
        return {"kind": "iot", "confidence": 0.4, "evidence": evidence}
    return {"kind": "unknown", "confidence": 0.2, "evidence": evidence or ["no signature"]}


def fingerprint_frames(frames: Iterable[dict[str, Any]], *,
                       identifiers: bool = False,
                       salt: str | None = None) -> list[dict[str, Any]]:
    """Group frames by device and classify each; identifiers are hashes by default."""
    active_salt = salt if salt is not None else ensure_salt()
    grouped: dict[str, dict[str, Any]] = {}
    for frame in frames:
        mac = str(frame.get("sa") or "")
        if not mac or is_randomized_mac(mac) and not frame.get("ssid"):
            pass
        key = mac
        entry = grouped.setdefault(key, {"frames": 0, "probes": set(), "vendor": "",
                                         "ht": False, "vht": False, "he": False,
                                         "ssid": "", "subtype": -1, "type": -1,
                                         "rssi": []})
        entry["frames"] += 1
        entry["probes"].update(frame.get("probed_ssids") or [])
        entry["vendor"] = entry["vendor"] or str(frame.get("vendor") or "")
        entry["ht"] = entry["ht"] or bool(frame.get("ht"))
        entry["vht"] = entry["vht"] or bool(frame.get("vht"))
        entry["he"] = entry["he"] or bool(frame.get("he"))
        entry["ssid"] = entry["ssid"] or str(frame.get("ssid") or "")
        entry["subtype"] = _int(frame.get("subtype"), entry["subtype"])
        entry["type"] = _int(frame.get("type"), entry["type"])
        rssi = _int(frame.get("rssi"), -100)
        if rssi:
            entry["rssi"].append(rssi)
    result: list[dict[str, Any]] = []
    for mac, entry in grouped.items():
        vendor = _vendor_from_mac(mac) or entry["vendor"]
        classification = classify_frame({
            "sa": mac, "ssid": entry["ssid"], "subtype": entry["subtype"],
            "type": entry["type"], "ht": entry["ht"], "vht": entry["vht"],
            "he": entry["he"], "probed_ssids": sorted(entry["probes"]),
        }, vendor=vendor)
        rssis = entry["rssi"] or [-100]
        row = {
            "identifier": mac if identifiers else hash_prefix(device_hash(mac,
                                                                        salt=active_salt),
                                                              12),
            "vendor": vendor,
            "kind": classification["kind"],
            "confidence": classification["confidence"],
            "evidence": classification["evidence"],
            "probes": len(entry["probes"]),
            "frames": entry["frames"],
            "randomised_mac": is_randomized_mac(mac),
            "rssi": max(rssis),
        }
        result.append(row)
    return sorted(result, key=lambda row: (-row["confidence"], row["kind"],
                                           row["identifier"]))


def _vendor_from_mac(mac: str) -> str:
    from navig_home import discovery  # noqa: PLC0415 - optional expansion

    try:
        return discovery.vendor_for(mac)
    except Exception:  # noqa: BLE001
        return ""


# ── channel analysis ──────────────────────────────────────────────────


def analyze_channels(aps: list[dict[str, Any]]) -> dict[str, Any]:
    channels: dict[int, dict[str, Any]] = {}
    for ap in aps:
        channel = _int(ap.get("channel"), 0)
        if channel <= 0:
            continue
        entry = channels.setdefault(channel, {"channel": channel,
                                              "band": str(ap.get("band") or ""),
                                              "aps": 0, "beacons": 0,
                                              "strongest_rssi": -100})
        entry["aps"] += 1
        entry["beacons"] += _int(ap.get("beacons"), 0)
        entry["strongest_rssi"] = max(entry["strongest_rssi"],
                                      _int(ap.get("rssi"), -100))
    rows: list[dict[str, Any]] = []
    for channel, entry in sorted(channels.items()):
        row = dict(entry)
        row["co_channel"] = entry["aps"]
        row["adjacent"] = sum(other["aps"] for other in channels.values()
                              if other["channel"] != channel
                              and abs(other["channel"] - channel) <= 4)
        rows.append(row)
    recommendation = _recommend_channel(rows)
    return {
        "channels": rows,
        "recommendation": recommendation,
        "note": ("beacon counts are a coarse activity proxy, not airtime; "
                 "5 GHz channels do not overlap the same way as 2.4 GHz"),
    }


def _recommend_channel(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"channel": None, "reason": "no APs observed"}
    non_overlapping = [1, 6, 11]
    candidates = [row for row in rows if row["channel"] in non_overlapping]
    if not candidates:
        return {"channel": None,
                "reason": "no 1/6/11 APs observed; pick by hand after the survey"}
    best = min(candidates, key=lambda row: (row["beacons"], row["aps"],
                                            -row["strongest_rssi"]))
    return {"channel": best["channel"],
            "reason": f"least busy 1/6/11 channel ({best['aps']} APs, "
                      f"{best['beacons']} beacons)"}


# ── rogue AP analysis ─────────────────────────────────────────────────


def analyze_rogue(aps: list[dict[str, Any]],
                  known_aps: dict[str, list[str]] | None = None) -> dict[str, Any]:
    known_aps = known_aps or {}
    groups: dict[str, list[dict[str, Any]]] = {}
    for ap in aps:
        ssid = str(ap.get("ssid") or "")
        if ssid in ("", "<hidden>"):
            continue
        groups.setdefault(ssid, []).append(ap)
    findings: list[dict[str, Any]] = []
    for ssid, rows in sorted(groups.items()):
        bssids = {str(row.get("bssid") or "") for row in rows}
        securities = {str(row.get("security") or "") for row in rows}
        if len(bssids) > 1:
            findings.append({"ssid": ssid, "severity": "info",
                             "issue": "multiple BSSIDs",
                             "evidence": f"{len(bssids)} BSSIDs: "
                                         f"{', '.join(sorted(bssids)[:4])}"})
        if len(securities) > 1:
            weakest = "Open" if "Open" in securities else (
                "WEP" if "WEP" in securities else "")
            severity = "risk" if weakest else "warn"
            findings.append({"ssid": ssid, "severity": severity,
                             "issue": "security varies across BSSIDs",
                             "evidence": f"{', '.join(sorted(securities))}"})
        allowed = known_aps.get(ssid)
        for row in rows:
            bssid = str(row.get("bssid") or "")
            if allowed is not None and bssid not in allowed:
                findings.append({"ssid": ssid, "severity": "risk",
                                 "issue": "BSSID not in the known list",
                                 "evidence": f"{bssid} not allowed for {ssid}"})
            if not str(row.get("vendor") or ""):
                findings.append({"ssid": ssid, "severity": "warn",
                                 "issue": "unknown vendor OUI",
                                 "evidence": f"{bssid} has no vendor match"})
    return {"findings": findings,
            "risk": sum(1 for finding in findings if finding["severity"] == "risk"),
            "note": "possible evil twin when one SSID shows different security/BSSIDs"}


# ── heatmap ───────────────────────────────────────────────────────────


def heatmap_path() -> Path:
    return paths.home_dir() / HEATMAP_FILE


def load_heatmap(path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else heatmap_path()
    try:
        text = target.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return {"version": SCHEMA_VERSION, "samples": []}
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise HomeError(f"the heatmap file is not valid YAML: {str(exc)[:160]}") from exc
    samples = data.get("samples") if isinstance(data, dict) else []
    return {"version": SCHEMA_VERSION, "samples": samples if isinstance(samples, list)
            else []}


def save_heatmap(data: dict[str, Any], path: Path | None = None) -> Path:
    target = Path(path) if path is not None else heatmap_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return target


def add_heatmap_sample(label: str, payload: dict[str, Any], *,
                       path: Path | None = None) -> int:
    place = str(label or "").strip()
    if not place:
        raise UsageError("a heatmap sample needs --label <place>")
    data = load_heatmap(path)
    added = 0
    for ap in payload.get("aps") or []:
        data["samples"].append({
            "place": place,
            "ssid": str(ap.get("ssid") or ""),
            "bssid": str(ap.get("bssid") or ""),
            "channel": _int(ap.get("channel"), 0),
            "band": str(ap.get("band") or ""),
            "rssi": _int(ap.get("rssi"), -100),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        added += 1
    if added:
        save_heatmap(data, path)
    return added


def signal_bar(rssi: Any, width: int = 10) -> str:
    try:
        value = int(rssi)
    except (TypeError, ValueError):
        return "░" * width
    filled = max(0, min(width, round((max(-90, min(-30, value)) + 90) / 60 * width)))
    return "█" * filled + "░" * (width - filled)


def heatmap_summary(*, ssid: str = "", path: Path | None = None) -> dict[str, Any]:
    groups: dict[tuple[str, str], list[int]] = {}
    for sample in load_heatmap(path)["samples"]:
        name = str(sample.get("ssid") or "")
        if ssid and name != ssid:
            continue
        groups.setdefault((name, str(sample.get("place") or "")), []).append(
            _int(sample.get("rssi"), -100))
    rows: list[dict[str, Any]] = []
    for (name, place), values in sorted(groups.items()):
        rows.append({
            "ssid": name, "place": place,
            "aps": len(values),
            "min_rssi": min(values), "avg_rssi": round(sum(values) / len(values), 1),
            "max_rssi": max(values),
            "bar": signal_bar(round(sum(values) / len(values))),
        })
    return {"samples": sum(len(values) for values in groups.values()),
            "ssids": sorted({name for name, _ in groups}),
            "rows": rows}


def heatmap_csv(rows: list[dict[str, Any]], target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["ssid", "place", "aps",
                                                    "min_rssi", "avg_rssi",
                                                    "max_rssi"], extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return target


# ── analytics ─────────────────────────────────────────────────────────


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def analytics(payload: dict[str, Any]) -> dict[str, Any]:
    aps = payload.get("aps") or []
    stations = payload.get("stations") or []
    vendors: dict[str, int] = {}
    bands: dict[str, int] = {}
    securities: dict[str, int] = {}
    for ap in aps:
        vendor = str(ap.get("vendor") or "unknown")
        vendors[vendor] = vendors.get(vendor, 0) + 1
        bands[str(ap.get("band") or "unknown")] = bands.get(str(ap.get("band") or
                                                           "unknown"), 0) + 1
        securities[str(ap.get("security") or "unknown")] = securities.get(
            str(ap.get("security") or "unknown"), 0) + 1
    probes = sum(len(station.get("probed_ssids") or []) for station in stations)
    associated = sum(1 for station in stations if station.get("associated_bssid"))
    dwell = {"<10s": 0, "10-60s": 0, "1-5m": 0, ">=5m": 0, "unknown": 0}
    for station in stations:
        start, end = _parse_time(station.get("first_seen", "")), _parse_time(
            station.get("last_seen", ""))
        if start is None or end is None:
            dwell["unknown"] += 1
            continue
        seconds = max(0.0, (end - start).total_seconds())
        if seconds < 10:
            dwell["<10s"] += 1
        elif seconds < 60:
            dwell["10-60s"] += 1
        elif seconds < 300:
            dwell["1-5m"] += 1
        else:
            dwell[">=5m"] += 1
    return {
        "access_points": len(aps),
        "stations": len(stations),
        "vendors": dict(sorted(vendors.items(), key=lambda item: (-item[1], item[0]))),
        "bands": dict(sorted(bands.items())),
        "security": dict(sorted(securities.items(), key=lambda item: (-item[1],
                                                                     item[0]))),
        "probe_requests": probes,
        "associated": associated,
        "unassociated": max(0, len(stations) - associated),
        "dwell": dwell,
        "note": "aggregate only; no raw station identifiers are included",
    }


# ── WIDS ──────────────────────────────────────────────────────────────


def analyze_wids(frames: list[dict[str, Any]], *, capture_seconds: float = 0.0,
                 known_aps: dict[str, list[str]] | None = None) -> dict[str, Any]:
    known_aps = known_aps or {}
    deauth = [frame for frame in frames if _int(frame.get("subtype"), -1) == 12]
    disassoc = [frame for frame in frames if _int(frame.get("subtype"), -1) == 10]
    beacons = [frame for frame in frames if _int(frame.get("subtype"), -1) == 8]
    ssid_bssids: dict[str, set[str]] = {}
    for frame in beacons:
        ssid = str(frame.get("ssid") or "")
        if ssid:
            ssid_bssids.setdefault(ssid, set()).add(str(frame.get("bssid") or ""))
    findings: list[dict[str, Any]] = []
    seconds = max(1.0, float(capture_seconds or 1.0))
    for label, frames_in in (("deauth", deauth), ("disassoc", disassoc)):
        if frames_in:
            findings.append({
                "id": label,
                "severity": "warn" if len(frames_in) < 10 else "risk",
                "detail": f"{len(frames_in)} {label} frame(s) "
                          f"({len(frames_in) / seconds:.2f}/s)",
            })
    for ssid, bssids in sorted(ssid_bssids.items()):
        if len(bssids) > 1:
            allowed = known_aps.get(ssid)
            new = sorted(bssids - set(allowed or [])) if allowed else []
            findings.append({
                "id": "multiple_bssids",
                "severity": "risk" if new else "info",
                "detail": f"{ssid}: {len(bssids)} BSSIDs"
                          + (f" (new: {', '.join(new[:3])})" if new else ""),
            })
    if deauth and disassoc:
        findings.append({"id": "disruption", "severity": "warn",
                         "detail": "deauth and disassoc both observed"})
    return {"findings": findings,
            "counts": {"deauth": len(deauth), "disassoc": len(disassoc),
                       "beacons": len(beacons)},
            "rates": {"deauth_per_second": round(len(deauth) / seconds, 3),
                      "disassoc_per_second": round(len(disassoc) / seconds, 3)},
            "note": PASSIVE_NOTE}


# ── history (SQLite) ──────────────────────────────────────────────────


class HistoryStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else paths.home_dir() / HISTORY_FILE
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(self.path))
        self.connection.execute("PRAGMA busy_timeout = 5000")
        self.connection.row_factory = sqlite3.Row
        self._init()

    def _init(self) -> None:
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS surveys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                captured_at TEXT NOT NULL,
                backend TEXT,
                band TEXT,
                seconds INTEGER,
                access_points INTEGER,
                stations INTEGER
            );
            CREATE TABLE IF NOT EXISTS aps (
                survey_id INTEGER NOT NULL REFERENCES surveys(id),
                ssid TEXT, bssid TEXT, channel INTEGER, band TEXT,
                rssi INTEGER, security TEXT, vendor TEXT, beacons INTEGER
            );
        """)
        self.connection.commit()

    def append_survey(self, payload: dict[str, Any]) -> int:
        summary = payload.get("summary") or {}
        cursor = self.connection.execute(
            "INSERT INTO surveys(captured_at, backend, band, seconds, access_points,"
            " stations) VALUES (?,?,?,?,?,?)",
            (str(payload.get("captured_at") or datetime.now(timezone.utc).isoformat()),
             str(payload.get("backend") or ""), str(payload.get("band") or ""),
             _int(payload.get("seconds"), 0), _int(summary.get("access_points"), 0),
             _int(summary.get("stations"), 0)))
        survey_id = int(cursor.lastrowid or 0)
        for ap in payload.get("aps") or []:
            self.connection.execute(
                "INSERT INTO aps(survey_id, ssid, bssid, channel, band, rssi, security,"
                " vendor, beacons) VALUES (?,?,?,?,?,?,?,?,?)",
                (survey_id, str(ap.get("ssid") or ""), str(ap.get("bssid") or ""),
                 _int(ap.get("channel"), 0), str(ap.get("band") or ""),
                 _int(ap.get("rssi"), -100), str(ap.get("security") or ""),
                 str(ap.get("vendor") or ""), _int(ap.get("beacons"), 0)))
        self.connection.commit()
        return survey_id

    def trends(self, *, ssid: str = "", limit: int = 20) -> list[dict[str, Any]]:
        query = ("SELECT surveys.captured_at, surveys.backend, aps.ssid, aps.bssid,"
                 " aps.channel, aps.band, aps.rssi, aps.beacons, aps.security"
                 " FROM aps JOIN surveys ON surveys.id = aps.survey_id")
        params: list[Any] = []
        if ssid:
            query += " WHERE aps.ssid = ?"
            params.append(ssid)
        query += " ORDER BY surveys.id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = [dict(row) for row in self.connection.execute(query, params)]
        return list(reversed(rows))

    def prune(self, *, days: int = 30) -> int:
        cutoff = datetime.now(timezone.utc).timestamp() - max(1, int(days)) * 86400
        old_ids = [row["id"] for row in self.connection.execute(
            "SELECT id, captured_at FROM surveys")
            if _timestamp(row["captured_at"]) is not None
            and _timestamp(row["captured_at"]) < cutoff]
        for survey_id in old_ids:
            self.connection.execute("DELETE FROM aps WHERE survey_id = ?", (survey_id,))
            self.connection.execute("DELETE FROM surveys WHERE id = ?", (survey_id,))
        self.connection.commit()
        return len(old_ids)

    def close(self) -> None:
        self.connection.close()


def _timestamp(value: str) -> float | None:
    text = str(value or "").replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


# ── capture bundles (pcap + csv + netxml) ─────────────────────────────


def validate_band(band: str) -> str:
    value = str(band or "abg").strip().lower()
    if value not in _VALID_BANDS:
        raise UsageError(f"--band {band!r} is not supported",
                         "one of: 6, a, b, g, abg, bg")
    if value == "6":
        raise NotConfigured("6 GHz cannot be captured on this adapter", BAND6_UNSUPPORTED)
    return value


def build_bundle_script(*, seconds: int, band: str, iface: str = "",
                        root: str = "/tmp/navig-capture") -> str:
    safe_root = re.sub(r"[^A-Za-z0-9_./-]", "", root)
    safe_iface = re.sub(r"[^A-Za-z0-9_.:-]", "", iface)
    safe_band = re.sub(r"[^abg]", "", band or "abg")
    return textwrap.dedent(f"""\
        #!/bin/bash
        exec > {safe_root}/run.out 2>&1
        set -u
        DIR={safe_root}
        IFACE="${{IFACE:-{safe_iface}}}"
        BAND="{safe_band}"
        DURATION={int(seconds)}
        OUT="$DIR/capture"
        mkdir -p "$DIR"
        SUDO_PASS=""
        if [ -f "$DIR/.sudo" ]; then IFS= read -r SUDO_PASS < "$DIR/.sudo"; fi
        if [ "$(id -u)" -eq 0 ]; then
            sudo_run() {{ "$@" ; }}
        else
            sudo_run() {{ printf '%s\\n' "$SUDO_PASS" | sudo -S "$@" 2>/dev/null ; }}
        fi
        STARTED=0
        MON=""
        find_monitor() {{
            iw dev 2>/dev/null | awk '/Interface/{{i=$2}} /type monitor/{{print i; exit}}'
        }}
        MON=$(find_monitor)
        if [ -z "$MON" ] && [ -n "$IFACE" ]; then
            sudo_run airmon-ng start "$IFACE" >/dev/null 2>&1
            STARTED=1
            MON=$(find_monitor)
        fi
        cleanup() {{
            if [ "$STARTED" = "1" ] && [ -n "$MON" ]; then
                sudo_run airmon-ng stop "$MON" >/dev/null 2>&1
            fi
            rm -f "$DIR/.sudo" "$DIR/run.sh"
        }}
        trap cleanup EXIT INT TERM
        if [ -z "$MON" ]; then echo "NO_MONITOR"; exit 3; fi
        sudo_run timeout "$DURATION" airodump-ng "$MON" --band "$BAND" \\
            --output-format pcap,csv,netxml --write-interval 1 -w "$OUT" >/dev/null 2>&1
        [ -f "$OUT-01.cap" ] && cp "$OUT-01.cap" "$DIR/result.pcap"
        [ -f "$OUT-01.csv" ] && cp "$OUT-01.csv" "$DIR/result.csv"
        if [ -f "$OUT-01.netxml" ]; then cp "$OUT-01.netxml" "$DIR/result.netxml"
        elif [ -f "$OUT-01.kismet.netxml" ]; then cp "$OUT-01.kismet.netxml" "$DIR/result.netxml"
        fi
        [ -f "$DIR/result.pcap" ] || [ -f "$DIR/result.csv" ] || exit 4
        echo OK
        """)


def _resolve_backend(backend: str, config: Any = None) -> str:
    resolved = wifi_survey.resolve_backend(backend, config)
    return resolved


def _write_staging(staging: Path, files: dict[str, bytes]) -> None:
    staging.mkdir(parents=True, exist_ok=True)
    for extension, content in files.items():
        (staging / f"capture.{extension}").write_bytes(content)


def _local_bundle(seconds: int, band: str, config: Any, runner: Runner | None) -> dict:
    run = runner or wifi_survey._run
    if wifi_survey.os.name == "nt":
        raise NotConfigured("the local capture backend is not available on Windows",
                            wifi_survey.VM_BOUNDARY)
    for tool in ("iw", "airmon-ng", "airodump-ng", "timeout"):
        if shutil.which(tool) is None:
            raise NotConfigured(f"the local capture needs {tool}",
                                "install aircrack-ng/iw or use --backend vm")
    if not wifi_survey._local_sudo_available(run):
        raise NotConfigured("the local capture needs passwordless sudo",
                            "run as root or use --backend vm")
    with tempfile.TemporaryDirectory(prefix="navig-bundle-") as temporary:
        root = Path(temporary)
        script = root / "capture.sh"
        script.write_bytes(build_bundle_script(seconds=seconds, band=band,
                                               iface="", root=str(root)).encode())
        run(["/bin/bash", str(script)], timeout=float(seconds) + 120)
        files: dict[str, bytes] = {}
        for extension in ("pcap", "csv", "netxml"):
            path = root / f"result.{extension}"
            if path.exists():
                files[extension] = path.read_bytes()
        if not files:
            raise ProviderError("the capture produced no files",
                                "check airodump-ng/airmon-ng in this environment")
        return files


def _vm_bundle(seconds: int, band: str, config: Any, runner: Runner | None) -> dict:
    vm_survey = wifi_survey
    cfg = config or vm_survey.read_vm_config()
    if cfg is None:
        raise NotConfigured("no Wi-Fi VM is configured", vm_survey.VM_BOUNDARY)
    if not vm_survey.vm_status(cfg, runner=runner)["running"]:
        raise NotConfigured("the Wi-Fi VM is not running",
                            "start it with `navig home wifi vm start`")
    password = vm_survey.vm_password()
    run = runner or vm_survey._run
    guest_root = "/tmp/navig-capture"
    with tempfile.TemporaryDirectory(prefix="navig-bundle-") as temporary:
        root = Path(temporary)
        script = root / "capture.sh"
        script.write_bytes(build_bundle_script(seconds=seconds, band=band,
                                               iface=cfg.iface,
                                               root=guest_root).encode())
        secret = root / ".sudo"
        secret.write_bytes((password + "\n").encode())
        guest_script = f"{guest_root}/capture.sh"
        guest_secret = f"{guest_root}/.sudo"
        try:
            vm_survey._vmrun(["-gu", cfg.user, "-gp", password,
                              "createDirectoryInGuest", cfg.vmx, guest_root],
                             runner=run, timeout=30)
            vm_survey._copy_to_guest(cfg, script, guest_script, runner=run)
            vm_survey._copy_to_guest(cfg, secret, guest_secret, runner=run)
        finally:
            secret.unlink(missing_ok=True)
        files: dict[str, bytes] = {}
        try:
            # wifi_survey's helper assumes its own guest root; this bundle uses
            # /tmp/navig-capture, so invoke the guest script explicitly.
            vm_survey._vmrun(["-gu", cfg.user, "-gp", password, "runProgramInGuest",
                              cfg.vmx, "/bin/bash", guest_script],
                             runner=run, timeout=float(seconds) + 120)
            for extension in ("pcap", "csv", "netxml"):
                target = root / f"result.{extension}"
                try:
                    vm_survey._copy_from_guest(cfg, f"{guest_root}/result.{extension}",
                                               target, runner=run)
                except HomeError:
                    continue
                if target.exists():
                    files[extension] = target.read_bytes()
            if not files:
                raise ProviderError(
                    "the VM capture produced no pcap/csv/netxml",
                    "check `iw dev` and `airmon-ng` in the VM; install tshark for "
                    "fingerprinting")
        finally:
            for guest in (guest_script, guest_secret, f"{guest_root}/result.pcap",
                          f"{guest_root}/result.csv", f"{guest_root}/result.netxml",
                          f"{guest_root}/run.out"):
                try:
                    vm_survey._delete_guest(cfg, guest, runner=run)
                except HomeError:
                    pass
        return files


def capture_bundle(*, seconds: int = 30, band: str = "abg",
                   backend: str = "auto", out_dir: str | Path | None = None,
                   config: Any = None, runner: Runner | None = None) -> dict[str, Any]:
    """Capture pcap+csv+netxml into a timestamped directory (atomic staging)."""
    seconds = wifi_survey.validate_seconds(seconds)
    band = validate_band(band)
    resolved = _resolve_backend(backend, config)
    files = (_vm_bundle if resolved == "vm" else _local_bundle)(seconds, band,
                                                               config, runner)
    target = capture_path(out_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=str(target.parent)))
    try:
        _write_staging(staging, files)
        if target.exists():
            for existing in target.iterdir():
                existing.unlink()
            staging.mkdir(exist_ok=True)
            for produced in staging.iterdir():
                os.replace(produced, target / produced.name)
        else:
            os.replace(staging, target)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise ProviderError(f"could not write the capture to {target}: {exc}",
                            "check disk space and permissions") from exc
    result: dict[str, Any] = {
        "ok": True, "dir": str(target), "backend": resolved,
        "seconds": seconds, "band": band,
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "files": {extension: str(target / f"capture.{extension}")
                  for extension in sorted(files)},
        "note": "captures contain raw MACs; reports redact them by default",
    }
    return result


def read_capture_csv(capture: dict[str, Any]) -> str:
    files = capture.get("files") or {}
    path = files.get("csv")
    if not path or not Path(path).exists():
        raise ProviderError("the capture has no CSV", "retry with `navig home wifi capture`")
    return Path(path).read_text(encoding="utf-8", errors="replace")


def read_capture_pcap(capture: dict[str, Any]) -> Path:
    files = capture.get("files") or {}
    pcap = files.get("pcap")
    if not pcap or not Path(pcap).exists():
        raise ProviderError("the capture has no pcap", "retry with `navig home wifi capture`")
    return Path(pcap)



def channel_from_frequency(frequency: Any) -> int:
    """Channel number from a centre frequency in MHz (2.4/5 GHz; 6 GHz when known)."""
    value = _int(frequency, 0)
    if value == 2484:
        return 14
    if 2412 <= value <= 2472:
        return (value - 2407) // 5
    if 5000 <= value <= 5925:
        return (value - 5000) // 5
    if 5955 <= value <= 7115:
        return (value - 5950) // 5
    return 0


def frames_to_aps(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Best-effort AP rows from beacon/probe-response frames (pcap path)."""
    found: dict[str, dict[str, Any]] = {}
    for frame in frames:
        subtype = _int(frame.get("subtype"), -1)
        if subtype not in (5, 8):
            continue
        bssid = str(frame.get("bssid") or frame.get("sa") or "")
        if not bssid:
            continue
        entry = found.setdefault(bssid, {
            "ssid": str(frame.get("ssid") or "<hidden>"),
            "bssid": bssid, "channel": 0, "band": "", "rssi": _int(frame.get("rssi"), -100),
            "security": str(frame.get("security") or ""), "beacons": 0,
            "vendor": _vendor_from_mac(bssid),
        })
        channel = _int(frame.get("channel"), 0)
        if channel:
            entry["channel"] = channel
        entry["beacons"] += 1
        entry["rssi"] = max(entry["rssi"], _int(frame.get("rssi"), -100))
        if frame.get("ssid"):
            entry["ssid"] = str(frame["ssid"])
    for entry in found.values():
        entry["band"] = wifi_survey.band_for_channel(entry["channel"])
    return sorted(found.values(), key=lambda item: (-item["rssi"], item["bssid"]))


def record_survey(payload: dict[str, Any]) -> int:
    """Append a survey payload to history; a broken store must not break the command."""
    try:
        store = HistoryStore()
        try:
            return store.append_survey(payload)
        finally:
            store.close()
    except (HomeError, OSError, sqlite3.Error):
        return 0
