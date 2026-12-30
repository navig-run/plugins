"""_pin_default_profile + _copy_min_profile — the throwaway copy must open the RIGHT slot.

Chrome reopens profile.last_active_profiles (else last_used), NOT Default, so a copy whose
Local State names other profiles launches them instead and the cookies copied into Default
are never loaded — measured as a 0-cookie capture on an all-"Profile N" machine. Pure file
I/O here; no browser.
"""

from __future__ import annotations

import json
from pathlib import Path

from navig_browser.system_chrome import _copy_min_profile, _pin_default_profile


def test_pin_rewrites_last_active_and_keeps_the_abe_key(tmp_path: Path) -> None:
    ls = tmp_path / "Local State"
    ls.write_text(json.dumps({
        "profile": {"last_used": "Profile 5", "last_active_profiles": ["Profile 5", "Profile 2"]},
        "os_crypt": {"encrypted_key": "KEEP-ME", "app_bound_encrypted_key": "KEEP-ME-TOO"},
    }), encoding="utf-8")
    _pin_default_profile(ls)
    data = json.loads(ls.read_text(encoding="utf-8"))
    assert data["profile"]["last_used"] == "Default"
    assert data["profile"]["last_active_profiles"] == ["Default"]
    assert data["os_crypt"] == {"encrypted_key": "KEEP-ME", "app_bound_encrypted_key": "KEEP-ME-TOO"}


def test_pin_tolerates_missing_or_broken_local_state(tmp_path: Path) -> None:
    _pin_default_profile(tmp_path / "absent")  # no file — must not raise
    bad = tmp_path / "Local State"
    bad.write_text("not json", encoding="utf-8")
    _pin_default_profile(bad)  # must not raise


def test_copy_maps_a_named_profile_onto_default_and_pins_it(tmp_path: Path) -> None:
    src = tmp_path / "User Data"
    (src / "Profile 4" / "Network").mkdir(parents=True)
    (src / "Profile 4" / "Network" / "Cookies").write_bytes(b"COOKIEDB")
    (src / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Profile 4", "last_active_profiles": ["Profile 4"]}}),
        encoding="utf-8",
    )
    (src / "First Run").write_text("", encoding="utf-8")
    dst = tmp_path / "copy"
    _copy_min_profile(src, dst, "Profile 4")
    # the named profile's cookie DB lands in Default/ (the slot the browser will open)
    assert (dst / "Default" / "Network" / "Cookies").read_bytes() == b"COOKIEDB"
    data = json.loads((dst / "Local State").read_text(encoding="utf-8"))
    assert data["profile"]["last_active_profiles"] == ["Default"]
