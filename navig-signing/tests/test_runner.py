"""Tests for the NAVIG signing plugin runner (no Windows signing tooling required).

Real MakeAppx/SignTool round-trips live in the repositories' PowerShell suites; these tests
guard discovery, path safety, command construction and the "no signing route" boundary.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig_signing import runner

POLICY = {
    "schemaVersion": 1,
    "domain": "navig",
    "publisher": {"displayName": "NAVIG"},
    "production": {"enforced": False, "expectedCertificateSubjectPrefix": "CN=NAVIG"},
    "store": {"signer": "partner-center", "signingModel": "Store re-signs uploads"},
}


def make_project(tmp_path: Path, *, layout: str = "packaging/signing") -> Path:
    home = tmp_path / layout
    home.mkdir(parents=True)
    (home / "policy.json").write_text(json.dumps(POLICY), encoding="utf-8")
    (home / "verify-signature.ps1").write_text("# verifier", encoding="utf-8")
    (home / "sign-artifact.ps1").write_text("# signer", encoding="utf-8")
    (home / "Test-SigningReadiness.ps1").write_text("# readiness", encoding="utf-8")
    return tmp_path


class TestDiscovery:
    def test_finds_packaging_signing_layout(self, tmp_path: Path):
        project = make_project(tmp_path)
        assert runner.find_signing_home(project) == project / "packaging" / "signing"

    def test_finds_signing_layout(self, tmp_path: Path):
        project = make_project(tmp_path, layout="signing")
        assert runner.find_signing_home(project) == project / "signing"

    def test_unconfigured_project_has_no_home(self, tmp_path: Path):
        assert runner.find_signing_home(tmp_path) is None
        assert runner.signing_status(tmp_path)["state"] == "NO_POLICY"

    def test_policy_is_read(self, tmp_path: Path):
        project = make_project(tmp_path)
        assert runner.read_policy(project)["domain"] == "navig"


class TestArtifacts:
    def test_latest_artifact_is_newest(self, tmp_path: Path):
        project = make_project(tmp_path)
        release = project / "release"
        release.mkdir()
        old = release / "old.exe"
        new = release / "new.msix"
        old.write_bytes(b"MZ")
        new.write_bytes(b"PK")
        import os
        import time

        os.utime(old, (time.time() - 1000, time.time() - 1000))
        assert runner.latest_artifact(project) == new

    def test_artifact_outside_project_is_refused(self, tmp_path: Path):
        project = make_project(tmp_path / "project")
        outside = tmp_path / "outside.exe"
        outside.write_bytes(b"MZ")
        with pytest.raises(runner.SigningError, match="outside the project"):
            runner._inside(project, outside)

    def test_unsupported_suffix_is_refused(self, tmp_path: Path):
        project = make_project(tmp_path)
        weird = project / "notes.txt"
        weird.write_text("x")
        with pytest.raises(runner.SigningError, match="unsupported artifact"):
            runner._inside(project, weird)


class TestVerify:
    def test_verify_calls_the_project_verifier_with_mode(self, tmp_path: Path, monkeypatch):
        project = make_project(tmp_path)
        artifact = project / "release" / "app.exe"
        artifact.parent.mkdir()
        artifact.write_bytes(b"MZ")
        calls = {}

        def fake_run(script, *args, timeout=300):
            calls["script"] = script
            calls["args"] = args
            return {"exitCode": 0, "json": {"ok": True, "artifacts": [{"status": "SIGNED_AND_VERIFIED"}]}, "text": ""}

        monkeypatch.setattr(runner, "run_json", fake_run)
        result = runner.verify(project, artifact=artifact, mode="production")
        assert result["ok"] is True
        assert calls["script"].name == "verify-signature.ps1"
        assert "-Mode" in calls["args"] and "production" in calls["args"]
        assert "-Json" in calls["args"]

    def test_verify_without_policy_is_refused(self, tmp_path: Path):
        with pytest.raises(runner.SigningError, match="no signing policy"):
            runner.verify(tmp_path)


class TestSign:
    def test_sign_requires_approval(self, tmp_path: Path):
        project = make_project(tmp_path)
        artifact = project / "release" / "app.exe"
        artifact.parent.mkdir()
        artifact.write_bytes(b"MZ")
        with pytest.raises(runner.SigningError, match="--approve sign"):
            runner.sign(project, artifact=artifact, mode="dev")

    def test_sign_delegates_to_project_signer(self, tmp_path: Path, monkeypatch):
        project = make_project(tmp_path)
        artifact = project / "release" / "app.exe"
        artifact.parent.mkdir()
        artifact.write_bytes(b"MZ")
        calls = {}

        def fake_run(script, *args, timeout=300):
            calls["script"] = script
            calls["args"] = args
            return {"exitCode": 0, "json": {"ok": True, "mode": "dev"}, "text": ""}

        monkeypatch.setattr(runner, "run_json", fake_run)
        result = runner.sign(project, artifact=artifact, mode="dev", approve=True)
        assert result["ok"] is True
        assert calls["script"].name == "sign-artifact.ps1"
        assert "-Mode" in calls["args"] and "dev" in calls["args"]

    def test_sign_refuses_artifact_outside_project(self, tmp_path: Path):
        project = make_project(tmp_path / "project")
        outside = tmp_path / "outside.exe"
        outside.write_bytes(b"MZ")
        with pytest.raises(runner.SigningError, match="outside the project"):
            runner.sign(project, artifact=outside, mode="dev", approve=True)


class TestReadinessAndGuide:
    def test_readiness_runs_the_project_report(self, tmp_path: Path, monkeypatch):
        project = make_project(tmp_path)
        monkeypatch.setattr(
            runner,
            "run_json",
            lambda *a, **k: {"exitCode": 0, "json": {"readiness": "ENROLLMENT_REQUIRED"}, "text": ""},
        )
        assert runner.readiness(project)["readiness"] == "ENROLLMENT_REQUIRED"

    def test_guide_lists_project_docs(self, tmp_path: Path):
        project = make_project(tmp_path)
        docs = project / "docs"
        docs.mkdir()
        (docs / "ENROLLMENT_GUIDE.md").write_text("# guide")
        data = runner.guide(project)
        assert data["ok"] is True
        assert any(path.endswith("ENROLLMENT_GUIDE.md") for path in data["guides"])


class TestSafetyBoundary:
    def test_plugin_exposes_no_signing_route(self):
        plugin_source = Path(runner.__file__).with_name("plugin.py").read_text(encoding="utf-8")
        assert "/api/deck/signing/sign" not in plugin_source
        assert "runner.sign(" not in plugin_source

    def test_mode_is_allowlisted(self):
        assert runner.allowed_mode("dev") == "dev"
        assert runner.allowed_mode("production") == "production"
        assert runner.allowed_mode("store") == "store"
        assert runner.allowed_mode("../../etc") == "production"
