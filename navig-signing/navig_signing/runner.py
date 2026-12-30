"""Safe bridge from NAVIG to a project's own Windows signing tooling.

A project that ships Windows artifacts owns a signing policy and the scripts that enforce
it (see the NAVIG repository's `packaging/signing/` and the Cybesis screensavers'
`signing/`). This module locates that tooling and invokes it with strict guardrails:

* read-only verbs never sign, export a key or touch a trust store;
* `sign` requires an explicit approval flag and uses the project's own signer, which
  performs the policy checks (path containment, development-certificate refusal, timestamp,
  verify-after-sign);
* artifact paths are constrained to the project directory;
* no key, password or certificate path is ever accepted as an argument.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

SIGNING_DIR_CANDIDATES = ("packaging/signing", "signing", "release/signing")
ARTIFACT_DIRS = ("release", "dist", "packaging/build", "src-tauri/target/release/bundle", "artifacts")
ARTIFACT_SUFFIXES = (".msix", ".msixbundle", ".msixupload", ".appxupload", ".exe", ".msi", ".dll", ".ps1")
STORE_SUFFIXES = (".msixupload", ".appxupload")
READ_ONLY = "read-only"
SIGNING = "signing"


class SigningError(RuntimeError):
    """A signing operation was refused or the project tooling is unusable."""


def find_signing_home(project_dir: str | Path) -> Path | None:
    """The project's signing directory (policy + scripts), or None when unconfigured."""
    root = Path(project_dir)
    for rel in SIGNING_DIR_CANDIDATES:
        home = root / rel
        if (home / "policy.json").is_file() and (home / "verify-signature.ps1").is_file():
            return home
    return None


def read_policy(project_dir: str | Path) -> dict[str, Any]:
    home = find_signing_home(project_dir)
    if not home:
        return {}
    try:
        data = json.loads((home / "policy.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _powershell() -> str | None:
    for name in ("pwsh", "powershell"):
        found = shutil.which(name)
        if found:
            return found
    return None


def run_json(script: Path, *args: str, timeout: int = 300) -> dict[str, Any]:
    """Run a project signing script that emits JSON. Returns {exitCode, json, text}."""
    powershell = _powershell()
    command = [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script), *args]
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell, path validated by the caller
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"exitCode": None, "json": None, "text": str(exc)[:500]}
    raw = (completed.stdout or "").strip()
    parsed: Any = None
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
    return {"exitCode": completed.returncode, "json": parsed, "text": (raw or completed.stderr or "")[:4000]}


def _require_home(project_dir: str | Path) -> Path:
    home = find_signing_home(project_dir)
    if not home:
        raise SigningError(
            "no signing policy in this project (expected packaging/signing/, signing/ or release/signing/ with policy.json + verify-signature.ps1)"
        )
    return home


def _inside(project_dir: str | Path, artifact: str | Path) -> Path:
    root = Path(project_dir).resolve()
    target = Path(artifact).resolve()
    if target == root or root not in target.parents:
        raise SigningError(f"refusing an artifact outside the project directory: {target}")
    if target.suffix.lower() not in ARTIFACT_SUFFIXES:
        raise SigningError(f"unsupported artifact type: {target.suffix or '(none)'}")
    return target


def latest_artifact(project_dir: str | Path) -> Path | None:
    root = Path(project_dir)
    found: list[Path] = []
    for rel in ARTIFACT_DIRS:
        base = root / rel
        if not base.is_dir():
            continue
        try:
            for entry in base.rglob("*"):
                if entry.is_file() and entry.suffix.lower() in ARTIFACT_SUFFIXES:
                    found.append(entry)
        except OSError:
            continue
    found.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    return found[0] if found else None


def signing_status(project_dir: str | Path, *, mode: str = "production") -> dict[str, Any]:
    """Policy summary without invoking anything (works on any OS)."""
    root = Path(project_dir).resolve()
    home = find_signing_home(root)
    policy = read_policy(root)
    if not home:
        return {"ok": False, "project": str(root), "state": "NO_POLICY", "policy": None}
    production = policy.get("production") or {}
    publisher = policy.get("publisher") or {}
    artifact = latest_artifact(root)
    return {
        "ok": True,
        "project": str(root),
        "state": "CONFIGURED" if not production.get("enforced") else "ENFORCED",
        "mode": mode,
        "policy": {
            "path": str(home / "policy.json"),
            "domain": policy.get("domain"),
            "schemaVersion": policy.get("schemaVersion"),
            "enforced": bool(production.get("enforced")),
            "publisher": publisher.get("displayName"),
            "certificateSubjectPrefix": production.get("expectedCertificateSubjectPrefix"),
        },
        "latestArtifact": str(artifact) if artifact else None,
        "storeSigning": {
            "signer": (policy.get("store") or {}).get("signer"),
            "note": (policy.get("store") or {}).get("signingModel"),
        },
    }


def verify(project_dir: str | Path, *, artifact: str | Path | None = None, mode: str = "production") -> dict[str, Any]:
    """Read-only verification through the project's verifier."""
    home = _require_home(project_dir)
    target = _inside(project_dir, artifact) if artifact else latest_artifact(project_dir)
    if target is None:
        raise SigningError("no built artifact found (pass --artifact)")
    if not target.exists():
        raise SigningError(f"artifact not found: {target}")
    result = run_json(
        home / "verify-signature.ps1",
        "-Path", str(target), "-Mode", mode, "-Json",
    )
    report = result.get("json")
    if not isinstance(report, dict):
        return {"ok": False, "error": "the project verifier produced no JSON", "detail": result.get("text"), "exitCode": result.get("exitCode")}
    return {"ok": bool(report.get("ok")), "mode": mode, "artifact": str(target), "report": report, "exitCode": result.get("exitCode")}


def readiness(project_dir: str | Path) -> dict[str, Any]:
    """Run the project's readiness report when it has one."""
    home = _require_home(project_dir)
    script = home / "Test-SigningReadiness.ps1"
    if not script.is_file():
        return {"ok": False, "error": "this project has no Test-SigningReadiness.ps1", "policy": str(home / "policy.json")}
    result = run_json(script, "-Json")
    report = result.get("json")
    return report if isinstance(report, dict) else {"ok": False, "error": "readiness produced no JSON", "detail": result.get("text")}


def sign(project_dir: str | Path, *, artifact: str | Path, mode: str = "dev", approve: bool = False) -> dict[str, Any]:
    """Sign an artifact with the project's signer. Requires explicit approval."""
    if not approve:
        raise SigningError("signing requires explicit approval: pass --approve sign")
    if mode not in ("dev", "production"):
        raise SigningError("mode must be dev or production")
    home = _require_home(project_dir)
    signer = home / "sign-artifact.ps1"
    if not signer.is_file():
        raise SigningError("this project's signing directory has no sign-artifact.ps1")
    target = _inside(project_dir, artifact)
    if not target.exists():
        raise SigningError(f"artifact not found: {target}")
    result = run_json(signer, "-Path", str(target), "-Mode", mode, "-Json")
    report = result.get("json")
    if not isinstance(report, dict):
        return {"ok": False, "error": "the project signer produced no JSON", "detail": result.get("text"), "exitCode": result.get("exitCode")}
    return {"ok": bool(report.get("ok")), "mode": mode, "artifact": str(target), "report": report, "exitCode": result.get("exitCode")}


def guide(project_dir: str | Path) -> dict[str, Any]:
    """Where the enrollment instructions live for this project."""
    root = Path(project_dir).resolve()
    home = find_signing_home(root)
    candidates = [
        root / "docs" / "ENROLLMENT_GUIDE.md",
        root / "signing" / "enrollment.md",
        root / "docs" / "SIGNING.md",
        root / "packaging" / "signing" / "README.md",
    ]
    found = [str(p) for p in candidates if p.is_file()]
    return {
        "ok": bool(found),
        "project": str(root),
        "signingHome": str(home) if home else None,
        "guides": found,
        "checklist": [
            "legal identity (SIRET for France) from official registry",
            "Azure Artifact Signing account + identity validation + certificate profile",
            "record it: signing/Set-ProductionIdentity.ps1 -Artifact <signed file> -Enforce",
            "protected GitHub environment for signing credentials",
        ],
    }


def allowed_mode(mode: str) -> str:
    return mode if mode in ("dev", "production", "store") else "production"
