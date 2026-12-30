"""Tests for read-only NAVIG signing inspection (`navig_msstore.signing`).

These are unit tests of the policy/identity/classification logic. They deliberately do not
claim that real production signing works: no test here signs anything or uses a production
certificate. Real MakeAppx/SignTool round-trips live in the repositories' PowerShell suites
(Cybesis `tests/signing/Test-SigningTooling.ps1`, NAVIG
`packaging/signing/Test-SigningTooling.ps1`).
"""

from __future__ import annotations

import datetime as dt
import json
import zipfile
from pathlib import Path


from navig_msstore import signing

NOW = dt.datetime(2026, 10, 20, tzinfo=dt.timezone.utc)
DEV_THUMB = "D351D04C938FB5FB19FDD55E1481C6B21FC29E5B"
DEV_SUBJECT = "CN=NAVIG (DEVELOPMENT ONLY), O=NAVIG"


def make_policy(**overrides):
    policy = {
        "schemaVersion": 1,
        "domain": "navig",
        "publisher": {
            "displayName": "NAVIG",
            "storePublisherCn": None,
            "packageIdentityPrefixes": ["NAVIG."],
            "certificateSubjectPrefix": "CN=NAVIG",
        },
        "development": {
            "certificateSubject": DEV_SUBJECT,
            "thumbprints": [DEV_THUMB],
            "trustInstalled": False,
        },
        "production": {
            "enforced": False,
            "expectedCertificateSubjectPrefix": "CN=NAVIG",
            "requireTimestamp": True,
            "minimumRemainingValidityDays": 30,
            "rejectDevelopmentCertificates": True,
            "rejectSelfSignedCertificates": True,
        },
        "artifacts": {
            "directDownload": {"extensions": [".exe"], "mustBeSignedWhenProductionEnforced": True},
            "storeUpload": {"extensions": [".msixupload"], "requireManifestIdentity": True},
        },
        "products": [
            {
                "id": "demo",
                "displayName": "Demo",
                "identityType": "tauri",
                "packageIdentity": "NAVIG.Demo",
                "appIdentifier": "dev.navig.demo",
                "status": "CONFIGURED — CERTIFICATE REQUIRED",
            }
        ],
    }
    policy.update(overrides)
    return policy


def make_signature(**overrides):
    base = {
        "available": True,
        "status": "Valid",
        "statusMessage": "Signature verified.",
        "subject": "CN=NAVIG, O=NAVIG",
        "issuer": "CN=Some Public CA, O=Some CA",
        "thumbprint": "B" * 40,
        "notBefore": "2026-01-01T00:00:00+00:00",
        "notAfter": "2027-10-20T00:00:00+00:00",
        "timestamped": True,
        "timestampUtc": "2026-10-01T00:00:00+00:00",
    }
    base.update(overrides)
    return base


def write_msix(path: Path, *, name="NAVIG.Demo", publisher="CN=NAVIG") -> Path:
    manifest = f"""<?xml version="1.0" encoding="utf-8"?>
<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10">
  <Identity Name="{name}" Publisher="{publisher}" Version="1.0.0.0" ProcessorArchitecture="x64" />
  <Properties><DisplayName>Demo</DisplayName></Properties>
</Package>"""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("AppxManifest.xml", manifest)
        archive.writestr("payload.txt", "payload")
    return path


class TestPolicyDiscovery:
    def test_finds_policy_in_the_expected_layouts(self, tmp_path: Path):
        nested = tmp_path / "packaging" / "signing"
        nested.mkdir(parents=True)
        policy_file = nested / "policy.json"
        policy_file.write_text(json.dumps(make_policy()), encoding="utf-8")
        assert signing.find_policy(tmp_path) == policy_file

    def test_no_policy_returns_none(self, tmp_path: Path):
        assert signing.find_policy(tmp_path) is None

    def test_malformed_policy_is_empty_not_guessed(self, tmp_path: Path):
        bad = tmp_path / "policy.json"
        bad.write_text("{not json", encoding="utf-8")
        assert signing.load_policy(bad) == {}


class TestIdentityDiscovery:
    def test_merges_store_identity_and_tauri_config(self, tmp_path: Path):
        (tmp_path / "store").mkdir()
        (tmp_path / "store" / "identity.json").write_text(
            json.dumps({"storeProductId": "9P0000000000", "packageIdentityName": "NAVIG.Demo"}),
            encoding="utf-8",
        )
        (tmp_path / "src-tauri").mkdir()
        (tmp_path / "src-tauri" / "tauri.conf.json").write_text(
            json.dumps(
                {
                    "identifier": "dev.navig.demo",
                    "productName": "Demo",
                    "version": "1.0.0",
                    "bundle": {"publisher": "NAVIG", "windows": {"certificateThumbprint": None, "timestampUrl": ""}},
                }
            ),
            encoding="utf-8",
        )
        identity = signing.discover_identity(tmp_path, make_policy())
        assert identity["storeProductId"] == "9P0000000000"
        assert identity["tauri"]["identifier"] == "dev.navig.demo"
        assert identity["product"]["id"] == "demo"

    def test_missing_identity_is_not_invented(self, tmp_path: Path):
        identity = signing.discover_identity(tmp_path, make_policy())
        assert identity["storeProductId"] is None
        assert identity["tauri"] is None


class TestPackageManifest:
    def test_reads_msix_manifest(self, tmp_path: Path):
        msix = write_msix(tmp_path / "demo.msix")
        manifest = signing.read_appx_manifest(msix)
        assert manifest["name"] == "NAVIG.Demo"
        assert manifest["publisher"] == "CN=NAVIG"
        assert manifest["version"] == "1.0.0.0"

    def test_descends_upload_to_bundle_to_msix(self, tmp_path: Path):
        msix = write_msix(tmp_path / "inner.msix")
        # a bundle is a zip containing an .msix
        bundle = tmp_path / "demo.msixbundle"
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.write(msix, "inner.msix")
        upload = tmp_path / "demo.msixupload"
        with zipfile.ZipFile(upload, "w") as archive:
            archive.write(bundle, "demo.msixbundle")
        manifest = signing.read_appx_manifest(upload)
        assert manifest["name"] == "NAVIG.Demo"

    def test_non_package_returns_none(self, tmp_path: Path):
        plain = tmp_path / "plain.exe"
        plain.write_bytes(b"MZ")
        assert signing.read_appx_manifest(plain) is None


class TestClassification:
    def test_trusted_expected_publisher_passes_production(self):
        result = signing.classify_signature(make_signature(), make_policy(), mode="production", now=NOW)
        assert result["classification"] == signing.SIGNED
        assert result["pass"] is True

    def test_development_signature_passes_dev_and_fails_production(self):
        sig = make_signature(subject=DEV_SUBJECT, issuer=DEV_SUBJECT, thumbprint=DEV_THUMB)
        dev = signing.classify_signature(sig, make_policy(), mode="dev", now=NOW)
        prod = signing.classify_signature(sig, make_policy(), mode="production", now=NOW)
        assert dev["classification"] == signing.DEV_SIGNED and dev["pass"] is True
        assert prod["classification"] == signing.DEV_SIGNED and prod["pass"] is False
        assert prod["development"] is True

    def test_unsigned_fails_everywhere(self):
        sig = make_signature(status="NotSigned", subject=None, thumbprint=None, timestamped=False)
        for mode in ("dev", "production"):
            result = signing.classify_signature(sig, make_policy(), mode=mode, now=NOW)
            assert result["classification"] == signing.UNSIGNED
            assert result["pass"] is False

    def test_tampering_is_detected(self):
        sig = make_signature(status="HashMismatch")
        result = signing.classify_signature(sig, make_policy(), mode="dev", now=NOW)
        assert result["classification"] == signing.TAMPERED

    def test_expired_certificate_fails(self):
        sig = make_signature(notAfter="2026-09-01T00:00:00+00:00")
        result = signing.classify_signature(sig, make_policy(), mode="production", now=NOW)
        assert result["classification"] == signing.EXPIRED

    def test_expiring_soon_is_flagged(self):
        sig = make_signature(notAfter="2026-11-01T00:00:00+00:00")
        result = signing.classify_signature(sig, make_policy(), mode="production", now=NOW)
        assert result["classification"] == signing.EXPIRING
        assert any("expires" in w for w in result["warnings"])

    def test_wrong_publisher_fails_production_only(self):
        sig = make_signature(subject="CN=Someone Else", issuer="CN=Some Public CA")
        assert signing.classify_signature(sig, make_policy(), mode="production", now=NOW)["pass"] is False
        assert signing.classify_signature(sig, make_policy(), mode="dev", now=NOW)["pass"] is True

    def test_missing_timestamp_fails_production(self):
        sig = make_signature(timestamped=False)
        result = signing.classify_signature(sig, make_policy(), mode="production", now=NOW)
        assert result["pass"] is False
        assert any("timestamp" in p for p in result["problems"])

    def test_untrusted_chain_fails(self):
        sig = make_signature(status="UnknownError", subject="CN=NAVIG", issuer="CN=Some Public CA")
        result = signing.classify_signature(sig, make_policy(), mode="production", now=NOW)
        assert result["classification"] == signing.UNTRUSTED

    def test_non_windows_degrades_to_unknown(self):
        result = signing.classify_signature({"available": False, "reason": "not windows"}, make_policy())
        assert result["classification"] == signing.UNKNOWN
        assert result["pass"] is False


class TestStoreArtifacts:
    def test_store_upload_without_verified_publisher_fails_closed(self, tmp_path: Path):
        upload = write_msix(tmp_path / "demo.msixupload")
        report = signing.verify_artifact(upload, make_policy(), mode="store", now=NOW)
        assert report["classification"] == signing.STORE_UNVERIFIED
        assert report["pass"] is False

    def test_store_upload_validates_identity_and_publisher(self, tmp_path: Path):
        policy = make_policy()
        policy["publisher"]["storePublisherCn"] = "CN=PARTNER-CENTER-CN"
        good = write_msix(tmp_path / "good.msixupload", publisher="CN=PARTNER-CENTER-CN", name="NAVIG.Demo")
        bad_publisher = write_msix(tmp_path / "bad.msixupload", publisher="CN=NAVIG", name="NAVIG.Demo")
        bad_name = write_msix(tmp_path / "badname.msixupload", publisher="CN=PARTNER-CENTER-CN", name="Other.App")
        assert signing.verify_artifact(good, policy, mode="store", now=NOW)["classification"] == signing.STORE_OK
        assert signing.verify_artifact(bad_publisher, policy, mode="store", now=NOW)["classification"] == signing.STORE_INVALID
        assert signing.verify_artifact(bad_name, policy, mode="store", now=NOW)["classification"] == signing.STORE_INVALID

    def test_direct_artifact_uses_authenticode_classification(self, tmp_path: Path):
        exe = tmp_path / "demo.exe"
        exe.write_bytes(b"MZ")
        report = signing.verify_artifact(
            exe, make_policy(), mode="production", now=NOW, signature=make_signature()
        )
        assert report["classification"] == signing.SIGNED
        assert report["pass"] is True


class TestSigningStatus:
    def _project(self, tmp_path: Path, *, enforced: bool = False) -> Path:
        nested = tmp_path / "packaging" / "signing"
        nested.mkdir(parents=True)
        policy = make_policy()
        policy["production"]["enforced"] = enforced
        (nested / "policy.json").write_text(json.dumps(policy), encoding="utf-8")
        (tmp_path / "release").mkdir()
        (tmp_path / "release" / "demo.exe").write_bytes(b"MZ")
        return tmp_path

    def test_unsigned_without_enrollment_is_configured_not_blocked(self, tmp_path: Path, monkeypatch):
        project = self._project(tmp_path, enforced=False)
        monkeypatch.setattr(signing, "read_authenticode_signature", lambda p: make_signature(status="NotSigned", subject=None, timestamped=False))
        monkeypatch.setattr(signing, "certificate_inventory", lambda policy, now=None: [])
        status = signing.signing_status(project, now=NOW)
        assert status["readiness"]["state"] == "CONFIGURED_CERTIFICATE_REQUIRED"

    def test_unsigned_with_enforced_production_is_blocked(self, tmp_path: Path, monkeypatch):
        project = self._project(tmp_path, enforced=True)
        monkeypatch.setattr(signing, "read_authenticode_signature", lambda p: make_signature(status="NotSigned", subject=None, timestamped=False))
        monkeypatch.setattr(signing, "certificate_inventory", lambda policy, now=None: [])
        status = signing.signing_status(project, now=NOW)
        assert status["readiness"]["state"] == "BLOCKED"
        assert status["readiness"]["blockers"]

    def test_development_signed_artifact_is_always_blocked(self, tmp_path: Path, monkeypatch):
        project = self._project(tmp_path, enforced=False)
        dev = make_signature(subject=DEV_SUBJECT, issuer=DEV_SUBJECT, thumbprint=DEV_THUMB)
        monkeypatch.setattr(signing, "read_authenticode_signature", lambda p: dev)
        monkeypatch.setattr(signing, "certificate_inventory", lambda policy, now=None: [])
        status = signing.signing_status(project, now=NOW)
        assert status["readiness"]["state"] == "BLOCKED"
        assert any("development signature" in b for b in status["readiness"]["blockers"])

    def test_no_policy_is_reported_not_faked(self, tmp_path: Path):
        status = signing.signing_status(tmp_path, verify=False)
        assert status["readiness"]["state"] == "NO_POLICY"

    def test_certificate_expiry_warns(self, tmp_path: Path, monkeypatch):
        project = self._project(tmp_path, enforced=False)
        monkeypatch.setattr(signing, "read_authenticode_signature", lambda p: make_signature())
        monkeypatch.setattr(
            signing,
            "certificate_inventory",
            lambda policy, now=None: [
                {"subject": "CN=NAVIG", "thumbprint": "C" * 40, "remainingDays": 12, "expired": False, "isDevelopment": False}
            ],
        )
        status = signing.signing_status(project, now=NOW)
        assert any("expires in 12 day" in w for w in status["readiness"]["warnings"])


class TestSafety:
    def test_module_never_signs_or_exports(self):
        source = Path(signing.__file__).read_text(encoding="utf-8")
        lowered = source.lower()
        # read-only inspection only: no signer invocation, no key export, no trust-store write
        assert "signtool sign" not in lowered
        assert "set-authenticodesignature" not in lowered
        assert "export-pfxcertificate" not in lowered
        assert "import-certificate" not in lowered
        assert "export-certificate" not in lowered

    def test_cache_returns_the_same_object(self, tmp_path: Path, monkeypatch):
        nested = tmp_path / "packaging" / "signing"
        nested.mkdir(parents=True)
        (nested / "policy.json").write_text(json.dumps(make_policy()), encoding="utf-8")
        monkeypatch.setattr(signing, "read_authenticode_signature", lambda p: make_signature())
        monkeypatch.setattr(signing, "certificate_inventory", lambda policy, now=None: [])
        first = signing.cached_status(tmp_path)
        second = signing.cached_status(tmp_path)
        assert first is second


class TestProjectsHubCard:
    def _project(self, tmp_path: Path) -> Path:
        nested = tmp_path / "packaging" / "signing"
        nested.mkdir(parents=True)
        (nested / "policy.json").write_text(json.dumps(make_policy()), encoding="utf-8")
        (tmp_path / "release").mkdir()
        (tmp_path / "release" / "demo.exe").write_bytes(b"MZ")
        return tmp_path

    def test_no_policy_means_no_card(self, tmp_path: Path):
        from navig_msstore.project_links import signing_card

        assert signing_card(str(tmp_path), "space") is None

    def test_card_reports_readiness_without_key_material(self, tmp_path: Path, monkeypatch):
        from navig_msstore.project_links import signing_card

        project = self._project(tmp_path)
        monkeypatch.setattr(signing, "read_authenticode_signature", lambda p: make_signature())
        monkeypatch.setattr(
            signing,
            "certificate_inventory",
            lambda policy, now=None: [
                {"subject": "CN=NAVIG (DEVELOPMENT ONLY), O=NAVIG", "thumbprint": "D" * 40, "remainingDays": 700, "expired": False, "isDevelopment": True}
            ],
        )
        card = signing_card(str(project), "space")
        assert card is not None
        assert "Windows signing" in card["title"]
        values = " ".join(str(m["value"]) for m in card["metrics"])
        assert "development" in values
        # the card carries status/metadata only — never key material or a thumbprint
        assert DEV_THUMB not in json.dumps(card)
