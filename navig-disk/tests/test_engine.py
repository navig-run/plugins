"""Engine tests — SMART parsing, verdict thresholds, inventory parsing."""
from __future__ import annotations

from navig_disk import engine

NVME = {
    "model_name": "Samsung SSD 980 PRO 1TB",
    "serial_number": "TESTSERIAL00001",
    "firmware_version": "3B2QGXA7",
    "smart_status": {"passed": True},
    "temperature": {"current": 52},
    "power_on_time": {"hours": 34515},
    "nvme_smart_health_information_log": {
        "percentage_used": 37,
        "available_spare": 100,
        "available_spare_threshold": 10,
        "media_errors": 0,
        "critical_warning": 0,
        "temperature": 52,
        "unsafe_shutdowns": 139,
    },
}

ATA = {
    "model_name": "WDC WD40EFRX",
    "smart_status": {"passed": True},
    "power_on_time": {"hours": 12000},
    "temperature": {"current": 38},
    "ata_smart_attributes": {"table": [
        {"id": 5, "raw": {"value": 4}},
        {"id": 9, "raw": {"value": 12000}},
        {"id": 194, "raw": {"value": 38}},
        {"id": 197, "raw": {"value": 2}},
        {"id": 198, "raw": {"value": 0}},
        {"id": 199, "raw": {"value": 1}},
    ]},
}


def _disk(**overrides) -> dict:
    base = {"id": 0, "name": "Samsung SSD 980 PRO 1TB", "health": "Healthy", "status": ["OK"]}
    base.update(overrides)
    return base


def test_fmt_bytes() -> None:
    assert engine.fmt_bytes(0) == "0 B"
    assert engine.fmt_bytes(1024) == "1.0 KB"
    assert engine.fmt_bytes(1024**4) == "1.0 TB"


def test_normalize_nvme() -> None:
    smart = engine.normalize_smart(NVME)
    assert smart["passed"] is True
    assert smart["temperature"] == 52
    assert smart["power_on_hours"] == 34515
    assert smart["nvme"]["percentage_used"] == 37
    assert smart["error"] is None


def test_verdict_healthy() -> None:
    result = engine.verdict(_disk(), engine.normalize_smart(NVME))
    assert result["level"] == "healthy"
    assert result["reasons"] == []


def test_verdict_wear_is_critical() -> None:
    worn = dict(NVME)
    worn["nvme_smart_health_information_log"] = dict(
        NVME["nvme_smart_health_information_log"], percentage_used=95
    )
    result = engine.verdict(_disk(), engine.normalize_smart(worn))
    assert result["level"] == "critical"
    assert any("wear" in reason for reason in result["reasons"])


def test_verdict_temperature_is_warning() -> None:
    hot = dict(NVME)
    hot["nvme_smart_health_information_log"] = dict(
        NVME["nvme_smart_health_information_log"], temperature=60
    )
    hot["temperature"] = {"current": 60}
    result = engine.verdict(_disk(), engine.normalize_smart(hot))
    assert result["level"] == "warning"
    assert any("temperature" in reason for reason in result["reasons"])


def test_verdict_ata_pending_sectors_is_critical() -> None:
    result = engine.verdict(_disk(media="HDD"), engine.normalize_smart(ATA))
    assert result["level"] == "critical"
    assert any("pending" in reason for reason in result["reasons"])


def test_verdict_without_smart_is_watch() -> None:
    result = engine.verdict(_disk(), None)
    assert result["level"] == "watch"


def test_verdict_smart_open_failure_is_watch_not_warning() -> None:
    smart = engine.normalize_smart({
        "smartctl": {
            "exit_status": 2,
            "messages": [{"string": "Smartctl open device: /dev/sdc failed: Open failed, Error=5"}],
        },
    })
    result = engine.verdict(_disk(), smart)
    assert result["level"] == "watch"
    assert any("elevated" in reason for reason in result["reasons"])


def test_verdict_windows_health_failure_is_critical() -> None:
    result = engine.verdict(_disk(health="Warning", status=["PredictiveFailure"]), None)
    assert result["level"] == "critical"


def test_parse_smart_scan_maps_physical_drive_index() -> None:
    text = (
        "/dev/sda -d nvme # /dev/sda, NVMe device\n"
        "/dev/sdc -d sat # /dev/sdc [SAT], ATA device\n"
        "/dev/sdh -d scsi # /dev/sdh, SCSI device\n"
        "# /dev/sde -d sat # open failed\n"
    )
    devices = engine.parse_smart_scan(text)
    assert [device["index"] for device in devices] == [0, 2, 7]
    assert [device["type"] for device in devices] == ["nvme", "sat", "scsi"]


def test_parse_windows_inventory() -> None:
    payload = {
        "disks": [{
            "id": 1, "name": "WD_BLACK SN850X", "media": "SSD", "bus": "NVMe",
            "size": 4000787030016, "health": "Healthy", "status": ["OK"],
            "serial": "TEST2", "firmware": "1.0",
        }],
        "volumes": [{
            "letter": "C", "label": "System", "fs": "NTFS",
            "size": 1000, "free": 400, "health": "Healthy", "drive_type": "Fixed",
        }],
    }
    data = engine._parse_windows_inventory(payload)
    assert data["disks"][0]["id"] == 1
    assert data["disks"][0]["media"] == "SSD"
    assert data["volumes"][0]["letter"] == "C"
    assert data["volumes"][0]["free"] == 400
