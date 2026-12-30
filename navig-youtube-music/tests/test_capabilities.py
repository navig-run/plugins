"""Capability/transport descriptors: one status per action, never "everything is available"."""

from __future__ import annotations

from navig_youtube_music import capabilities as caps


import pytest

from navig_youtube_music.download import Engine


@pytest.fixture(autouse=True)
def fake_download_engine(monkeypatch):
    monkeypatch.setattr(
        caps, "_download_engine",
        lambda: Engine("2026.07.04", "/bin/ffmpeg", "/bin/ffprobe"),
    )


def facts(**overrides):
    base = caps.LiveFacts(
        installed=True,
        running=True,
        app_version="1.8.4-rc.0",
        api_configured=True,
        api_verified=True,
        api_auth_required=True,
        token_present=True,
        token_valid=True,
        cdp_verified=True,
        cdp_port=9331,
        api_port=13091,
        events_available=True,
        writes_allowed=True,
        destructive_allowed=True,
    )
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def by_id(document, capability_id):
    return next(row for row in document["capabilities"] if row["id"] == capability_id)


def test_all_transports_capabilities_and_document_are_typed():
    document = caps.probe(facts())
    assert document["schema_version"] == "1.0"
    assert document["app"] == "youtube-music"
    assert document["transport_selection"]["selected"] == "native-api"
    assert [row["id"] for row in document["transports"]] == [
        "native-api", "cdp", "events", "windows-media", "official-api", "local-engine"
    ]
    statuses = {row["id"]: row["status"] for row in document["transports"]}
    assert statuses["native-api"] == caps.AVAILABLE
    assert statuses["cdp"] == caps.AVAILABLE
    assert statuses["windows-media"] == caps.UNSUPPORTED
    assert statuses["local-engine"] == caps.AVAILABLE


def test_document_never_claims_every_action_is_available():
    document = caps.probe(facts())
    assert document["all_available"] is False
    assert document["summary"][caps.UNSUPPORTED] >= 3
    assert by_id(document, "queue_remove")["status"] == caps.AVAILABLE
    assert by_id(document, "library_save")["status"] == caps.AVAILABLE
    assert by_id(document, "playlist_create")["status"] == caps.AVAILABLE
    assert by_id(document, "playlist_delete")["confirmation_required"] is True
    assert by_id(document, "upload_delete")["confirmation_required"] is True
    for capability_id in ("speed", "skip", "radio", "autoplay", "lyrics", "comments",
                         "stats", "stats_for_nerds", "playlist_export"):
        assert by_id(document, capability_id)["status"] == caps.AVAILABLE, capability_id
    assert by_id(document, "playlist_import")["status"] == caps.AVAILABLE
    assert by_id(document, "playlist_import")["support"] == "partial"
    assert by_id(document, "vibe")["status"] == caps.AVAILABLE
    assert by_id(document, "session")["status"] == caps.AVAILABLE
    assert by_id(document, "cast")["status"] == caps.UNSUPPORTED
    assert by_id(document, "remote_cloud_api")["status"] == caps.UNSUPPORTED
    assert by_id(document, "download")["status"] == caps.AVAILABLE
    assert by_id(document, "upload")["status"] == caps.AVAILABLE
    assert by_id(document, "import_local")["status"] == caps.AVAILABLE


def test_offline_app_degrades_every_transport_dependent_action():
    document = caps.probe(facts(installed=False, running=False, api_verified=False,
                                cdp_verified=False, token_valid=False))
    assert by_id(document, "play")["status"] == caps.OFFLINE
    assert by_id(document, "search")["status"] == caps.OFFLINE
    assert by_id(document, "import_local")["status"] == caps.OFFLINE
    assert by_id(document, "download")["status"] == caps.AVAILABLE
    assert by_id(document, "status")["status"] == caps.AVAILABLE, "local diagnostics still run"


def test_missing_pairing_is_authentication_required_not_offline():
    document = caps.probe(facts(token_present=False, token_valid=False))
    assert by_id(document, "play")["status"] == caps.AUTHENTICATION_REQUIRED
    assert by_id(document, "now")["status"] == caps.AUTHENTICATION_REQUIRED


def test_partial_support_is_labeled_not_hidden():
    document = caps.probe(facts())
    assert by_id(document, "mute")["support"] == "derived"
    assert by_id(document, "queue_remove")["support"] == "verified"
    assert by_id(document, "queue_remove")["confirmation_required"] is True


def test_cdp_only_reads_degrade_when_the_debug_port_is_missing():
    document = caps.probe(facts(cdp_verified=False, cdp_port=0))
    assert by_id(document, "search")["status"] == caps.DEGRADED
    assert by_id(document, "play")["status"] == caps.AVAILABLE, "control stays on the native API"


def test_destructive_policy_is_permission_denied():
    document = caps.probe(facts(destructive_allowed=False))
    assert by_id(document, "queue_clear")["status"] == caps.PERMISSION_DENIED


def test_every_confirmation_flag_is_truthful():
    document = caps.probe(facts())
    assert by_id(document, "queue_clear")["confirmation_required"] is True
    assert by_id(document, "attach")["confirmation_required"] is True
    assert by_id(document, "pause")["confirmation_required"] is False


def test_side_effects_and_permissions_are_classified():
    assert by_id(caps.probe(facts()), "pause")["side_effect"] == caps.REVERSIBLE
    assert caps.PERM_MUSIC_CONTROL in by_id(caps.probe(facts()), "pause")["permissions"]
    assert by_id(caps.probe(facts()), "queue_clear")["side_effect"] == caps.DESTRUCTIVE


def test_schema_references_point_to_shipped_files():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "navig_youtube_music" / "schemas"
    document = caps.probe(facts())
    for row in document["capabilities"]:
        for key in ("input_schema", "output_schema"):
            reference = row[key].split("#", 1)[0]
            assert (root / Path(reference).name).exists(), f"{row['id']} {key} -> {reference}"


def test_inputs_are_defined_for_actions_that_take_input():
    document = caps.probe(facts())
    for row in document["capabilities"]:
        if row["id"] in caps.INPUT_CAPABILITIES:
            assert row["input_schema"].endswith(f"#/{row['id']}"), row["id"]
        else:
            assert row["input_schema"].endswith("#/none"), row["id"]


def test_no_duplicate_capability_ids():
    ids = [capability.id for capability in caps.CATALOGUE]
    assert len(ids) == len(set(ids))
