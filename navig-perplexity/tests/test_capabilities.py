"""Capability discovery: the report must match what the live menu showed, including absence."""

from __future__ import annotations

import json
import time

from navig_perplexity import capabilities as caps

PROBE = {
    "modes": [
        {"role": "menuitemradio", "text": "Search", "checked": "true", "disabled": False},
        {"role": "menuitemradio", "text": "Deep research", "checked": "false", "disabled": False},
        {"role": "menuitemradio", "text": "Learn step by step", "checked": "false", "disabled": False},
        {"role": "menuitem", "text": "Model council Max", "checked": None, "disabled": False},
    ],
    "connectors": [
        {"role": "menuitemcheckbox", "text": "Web", "checked": "true", "disabled": False},
        {"role": "menuitemcheckbox", "text": "Academic", "checked": "false", "disabled": False},
        {"role": "menuitemcheckbox", "text": "Figma", "checked": "false", "disabled": False},
        {"role": "menuitemcheckbox", "text": "Similarweb (Perplexity Premium)",
         "checked": "false", "disabled": False},
    ],
    "file_input": {"found": True, "multiple": True, "accept": ".pdf,.md"},
    "computer_button": True,
}


def by_name(caps_list):
    return {cap.name: cap for cap in caps_list}


def test_modes_are_reported_from_their_radio_state():
    caps_list = by_name(caps.build_from_probe(PROBE))
    assert caps_list["search"].status == caps.VERIFIED
    assert caps_list["deep_research"].status == caps.VERIFIED
    assert caps_list["learn"].status == caps.VERIFIED
    assert "Deep research" in caps_list["deep_research"].evidence


def test_model_council_is_gated_because_it_is_a_plain_menu_item():
    cap = by_name(caps.build_from_probe(PROBE))["model_council"]
    assert cap.status == caps.GATED
    assert "no radio" in cap.evidence or "not selectable" in cap.limitations


def test_computer_is_verified_from_its_toggle():
    assert by_name(caps.build_from_probe(PROBE))["computer"].status == caps.VERIFIED


def test_upload_is_verified_only_when_the_input_exists():
    assert by_name(caps.build_from_probe(PROBE))["file_upload"].status == caps.VERIFIED
    without = dict(PROBE, file_input={"found": False})
    assert by_name(caps.build_from_probe(without))["file_upload"].status == caps.UNSUPPORTED


def test_connectors_are_listed_and_plan_tiers_are_flagged():
    caps_list = by_name(caps.build_from_probe(PROBE))
    assert caps_list["connectors"].status == caps.VERIFIED
    assert "4 connector" in caps_list["connectors"].evidence
    assert caps_list["connector:Figma"].status == caps.VERIFIED
    premium = caps_list["connector:Similarweb (Perplexity Premium)"]
    assert premium.status == caps.GATED
    assert "higher plan" in premium.limitations


def test_image_generation_is_prompt_triggered_and_reported_from_evidence():
    """It has no menu entry, so absence of a control is NOT absence of the capability — the
    probe upgrades it only when the live generation was observed; otherwise it stays unverified."""
    caps_list = by_name(caps.build_from_probe(PROBE))
    assert caps_list["image_generation"].status == caps.UNVERIFIED
    observed = dict(PROBE, image_generation=True)
    assert by_name(caps.build_from_probe(observed))["image_generation"].status == caps.VERIFIED
    assert "prompt" in caps_list["image_generation"].limitations


def test_video_generation_is_reported_unsupported():
    caps_list = by_name(caps.build_from_probe(PROBE))
    assert caps_list["video_generation"].status == caps.UNSUPPORTED


def test_uninspected_surfaces_are_unverified_not_claimed():
    caps_list = by_name(caps.build_from_probe(PROBE))
    assert caps_list["artifacts_surface"].status == caps.UNVERIFIED
    assert caps_list["projects"].status == caps.UNVERIFIED


def test_without_a_probe_everything_is_absent_not_guessed():
    caps_list = by_name(caps.build_from_probe({}))
    assert caps_list["deep_research"].status == caps.UNSUPPORTED
    assert caps_list["connectors"].status == caps.UNSUPPORTED
    assert caps_list["computer"].status == caps.UNSUPPORTED


def test_the_record_round_trips_and_ages(tmp_path):
    path = tmp_path / "capabilities.json"
    caps.save(caps.build_from_probe(PROBE), path)
    record = caps.load(path)
    assert caps.is_fresh(record)
    assert caps.find(record, "connector:Figma")["status"] == "verified"
    assert caps.find(record, "nope") is None
    stale = {"probed_at": time.time() - caps.CACHE_TTL_S - 60, "capabilities": []}
    assert not caps.is_fresh(stale)


def test_a_corrupt_cache_is_ignored(tmp_path):
    path = tmp_path / "capabilities.json"
    path.write_text("{not json", encoding="utf-8")
    assert caps.load(path) == {"probed_at": 0, "capabilities": []}


def test_the_saved_payload_is_json_ready(tmp_path):
    path = tmp_path / "capabilities.json"
    caps.save(caps.build_from_probe(PROBE), path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    cap = payload["capabilities"][0]
    assert set(cap) == {"name", "status", "kind", "evidence", "controls", "limitations",
                        "verified_at"}
    assert cap["verified_at"]
