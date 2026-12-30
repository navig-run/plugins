"""Read-only Windows signing inspection for NAVIG apps.

Two different signatures are involved in shipping a Windows app, and this module keeps
them apart:

* **Store-side signing** — the Microsoft Store re-signs MSIX/MSIXUPLOAD at ingestion with
  the publisher identity tied to the Partner Center account. There is no local signature
  to create, and a locally Authenticode-signed upload is a mistake.
* **Authenticode** — a publicly trusted certificate signs the artifacts users download
  directly (installer, portable exe, script). That is what Windows SmartScreen evaluates.

Nothing here signs, exports a key, writes a certificate store or contacts Microsoft. It
reads the app's signing policy (when the project has one), the app identity, the Windows
certificate store (public metadata only) and the signature on built artifacts.

Used by:
    navig mstore signing --dir <app> [--json]     operator surface
    register_link_provider("signing", ...)        Projects hub card (NAVIG OS)

Windows-only calls degrade cleanly elsewhere: artifacts are reported as ``UNKNOWN`` with an
explanatory reason instead of pretending they were verified.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import platform
import shutil
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

SCHEMA_VERSION = 1
DEV_MARKER = "DEVELOPMENT ONLY"
_ARTIFACT_SUFFIXES = (".msix", ".msixbundle", ".msixupload", ".appxupload", ".exe", ".msi", ".dll", ".ps1")
_STORE_SUFFIXES = (".msixupload", ".appxupload", ".msixbundle", ".appxbundle")
_POLICY_CANDIDATES = (
    "packaging/signing/policy.json",
    "signing/policy.json",
    "release/signing/policy.json",
    "build/signing/policy.json",
)
_ARTIFACT_DIRS = (
    "release",
    "dist",
    "packaging/build",
    "src-tauri/target/release/bundle",
)
_STATUS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_STATUS_TTL = 30.0

SIGNED = "SIGNED_AND_VERIFIED"
DEV_SIGNED = "DEV_SIGNED"
EXPIRED = "EXPIRED"
EXPIRING = "EXPIRING_SOON"
WRONG_PUBLISHER = "WRONG_PUBLISHER"
UNTRUSTED = "UNTRUSTED_CHAIN"
TAMPERED = "TAMPERED"
INVALID = "INVALID_SIGNATURE"
UNSIGNED = "UNSIGNED"
UNKNOWN = "UNKNOWN"
STORE_OK = "STORE_UPLOAD_OK"
STORE_INVALID = "STORE_UPLOAD_INVALID"
STORE_UNVERIFIED = "STORE_PUBLISHER_UNVERIFIED"


# ── policy / identity discovery ───────────────────────────────────────────────


def find_policy(project_dir: str | Path) -> Path | None:
    """The first signing policy in a project, in a deliberate order (no wandering)."""
    root = Path(project_dir)
    for rel in _POLICY_CANDIDATES:
        candidate = root / rel
        if candidate.is_file():
            return candidate
    return None


def load_policy(path: str | Path) -> dict[str, Any]:
    """Parse a policy file. A malformed policy is returned as ``{}`` — never guessed."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_store_identity(project_dir: str | Path) -> dict[str, Any]:
    """`store/identity.json` — the Partner Center product id + MSIX identity, if reserved."""
    return _read_json(Path(project_dir) / "store" / "identity.json")


def read_tauri_identity(project_dir: str | Path) -> dict[str, Any]:
    """Relevant Tauri bundle identity facts (identifier, publisher, signing config)."""
    conf_path = Path(project_dir) / "src-tauri" / "tauri.conf.json"
    conf = _read_json(conf_path)
    if not conf:
        return {}
    bundle = conf.get("bundle") or {}
    windows = (bundle.get("windows") or {}) if isinstance(bundle, dict) else {}
    return {
        "identifier": conf.get("identifier"),
        "productName": conf.get("productName"),
        "version": conf.get("version"),
        "publisher": bundle.get("publisher"),
        "certificateThumbprint": windows.get("certificateThumbprint"),
        "timestampUrl": windows.get("timestampUrl"),
    }


def read_appx_manifest(package: str | Path, *, depth: int = 0) -> dict[str, Any] | None:
    """Package/Identity from an MSIX-family file, descending upload→bundle→msix.

    Pure zip + XML parsing, so it works on any OS and never executes the package.
    """
    if depth > 3:
        return None
    path = Path(package)
    if not path.is_file():
        return None
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if "AppxManifest.xml" in names:
                root = ElementTree.fromstring(archive.read("AppxManifest.xml"))
                identity = _first_tag(root, "Identity")
                if identity is None:
                    return None
                props = _first_tag(root, "Properties")
                display = None
                if props is not None:
                    node = _first_tag(props, "DisplayName")
                    display = (node.text or "").strip() if node is not None else None
                return {
                    "name": identity.attrib.get("Name"),
                    "publisher": identity.attrib.get("Publisher"),
                    "version": identity.attrib.get("Version"),
                    "architecture": identity.attrib.get("ProcessorArchitecture"),
                    "displayName": display,
                }
            inner = [
                n
                for n in names
                if n.lower().endswith((".msix", ".appx", ".msixbundle", ".appxbundle"))
            ]
            if not inner:
                return None
            inner.sort(key=lambda n: archive.getinfo(n).file_size, reverse=True)
            member = inner[0]
            import tempfile

            with tempfile.TemporaryDirectory(prefix="navig-signing-") as tmp:
                target = Path(tmp) / Path(member).name
                with archive.open(member) as src, target.open("wb") as dst:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        dst.write(chunk)
                return read_appx_manifest(target, depth=depth + 1)
    except (OSError, zipfile.BadZipFile, ElementTree.ParseError):
        return None


def _first_tag(root: ElementTree.Element, name: str) -> ElementTree.Element | None:
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] == name:
            return node
    return None


def discover_identity(project_dir: str | Path, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge the identity sources a project can have, without inventing any value."""
    root = Path(project_dir)
    store = read_store_identity(root)
    tauri = read_tauri_identity(root)
    product = None
    for entry in (policy or {}).get("products") or []:
        if not isinstance(entry, dict):
            continue
        app_id = entry.get("appIdentifier") or entry.get("packageIdentity")
        if app_id and app_id in (tauri.get("identifier"), store.get("packageIdentityName")):
            product = entry
            break
    return {
        "storeProductId": store.get("storeProductId"),
        "packageIdentityName": store.get("packageIdentityName"),
        "publisherCN": store.get("publisherCN"),
        "tauri": tauri or None,
        "product": product,
        "publisher": (policy or {}).get("publisher") or {},
    }


# ── Windows signature + certificate reads (metadata only) ────────────────────


def _powershell_executable() -> str | None:
    """Prefer PowerShell 7 (`pwsh`) — Windows PowerShell 5.1 can fail to load the
    Security module in restricted environments, which silently breaks signature reads."""
    for name in ("pwsh", "powershell"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _run_powershell(script: str, env: dict[str, str] | None = None, timeout: int = 45) -> str:
    """Run a read-only PowerShell snippet and return stdout. Never logs credentials."""
    exe = _powershell_executable()
    if not exe:
        return ""
    merged = dict(os.environ)
    merged.update(env or {})
    merged.setdefault("NAVIG_SIGN_INSPECT", "1")
    completed = subprocess.run(  # noqa: S603 — fixed executable, no shell
        [
            exe,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=merged,
        check=False,
    )
    return completed.stdout or ""


_AUTH_SIGNATURE_PS = r"""
$ErrorActionPreference = 'Stop'
$p = $env:NAVIG_SIGN_PATH
try {
  $s = Get-AuthenticodeSignature -LiteralPath $p
} catch {
  [pscustomobject]@{ available = $false; reason = $_.Exception.Message } | ConvertTo-Json -Depth 4
  exit 0
}
function Iso($d) { if ($null -eq $d) { $null } else { $d.ToUniversalTime().ToString('o') } }
$out = [pscustomobject]@{
  available      = $true
  status         = [string]$s.Status
  statusMessage  = [string]$s.StatusMessage
  subject        = if ($s.SignerCertificate) { $s.SignerCertificate.Subject } else { $null }
  issuer         = if ($s.SignerCertificate) { $s.SignerCertificate.Issuer } else { $null }
  thumbprint     = if ($s.SignerCertificate) { $s.SignerCertificate.Thumbprint } else { $null }
  notBefore      = if ($s.SignerCertificate) { Iso $s.SignerCertificate.NotBefore } else { $null }
  notAfter       = if ($s.SignerCertificate) { Iso $s.SignerCertificate.NotAfter } else { $null }
  timestamped    = [bool]$s.TimeStamperCertificate
  timestampUtc   = if ($s.TimeStamperCertificate) { Iso $s.TimeStamperCertificate.NotBefore } else { $null }
}
$out | ConvertTo-Json -Depth 4
"""


def read_authenticode_signature(path: str | Path) -> dict[str, Any]:
    """Signature facts via Get-AuthenticodeSignature. Works for PE, MSI and MSIX."""
    if platform.system() != "Windows":
        return {"available": False, "reason": "Authenticode is only verifiable on Windows"}
    try:
        raw = _run_powershell(_AUTH_SIGNATURE_PS, {"NAVIG_SIGN_PATH": str(Path(path).resolve())})
        data = json.loads(raw.strip() or "{}")
        return data if isinstance(data, dict) else {"available": False, "reason": "unreadable response"}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"available": False, "reason": str(exc)[:200]}


_CERT_INVENTORY_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$prefixes = @($env:NAVIG_SIGN_SUBJECT_PREFIXES -split '\|\|\|' | Where-Object { $_ })
$thumbs   = @($env:NAVIG_SIGN_THUMBS -split '\|\|\|' | Where-Object { $_ })
$certs = Get-ChildItem Cert:\CurrentUser\My | Where-Object {
  $c = $_
  ($thumbs -contains $c.Thumbprint) -or ($prefixes | Where-Object { $c.Subject -like "$_*" })
}
$certs | ForEach-Object {
  [pscustomobject]@{
    subject       = $_.Subject
    issuer        = $_.Issuer
    thumbprint    = $_.Thumbprint
    notAfter      = $_.NotAfter.ToUniversalTime().ToString('o')
    selfSigned    = ($_.Subject -eq $_.Issuer)
    hasPrivateKey = [bool]$_.HasPrivateKey
  }
} | ConvertTo-Json -Depth 3
"""


def certificate_inventory(policy: dict[str, Any], *, now: dt.datetime | None = None) -> list[dict[str, Any]]:
    """Public certificate metadata for identities mentioned by the policy (no keys)."""
    if platform.system() != "Windows":
        return []
    publisher = policy.get("publisher") or {}
    dev = policy.get("development") or {}
    prefixes = [publisher.get("certificateSubjectPrefix"), dev.get("certificateSubject")]
    prefixes = [p for p in prefixes if p]
    thumbs = [str(t) for t in dev.get("thumbprints") or []]
    try:
        raw = _run_powershell(
            _CERT_INVENTORY_PS,
            {
                "NAVIG_SIGN_SUBJECT_PREFIXES": "|||".join(prefixes),
                "NAVIG_SIGN_THUMBS": "|||".join(thumbs),
            },
        )
        data = json.loads(raw.strip() or "[]")
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    now = now or dt.datetime.now(dt.timezone.utc)
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("thumbprint"):
            continue
        not_after = _parse_time(item.get("notAfter"))
        remaining = (not_after - now).days if not_after else None
        out.append(
            {
                "subject": item.get("subject"),
                "thumbprint": item.get("thumbprint"),
                "notAfter": item.get("notAfter"),
                "selfSigned": bool(item.get("selfSigned")),
                "hasPrivateKey": bool(item.get("hasPrivateKey")),
                "isDevelopment": DEV_MARKER in str(item.get("subject") or "")
                or str(item.get("thumbprint") or "") in thumbs,
                "remainingDays": remaining,
                "expired": bool(not_after and not_after <= now),
            }
        )
    return out


# ── classification (pure; unit-tested without Windows) ───────────────────────


def _parse_time(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def classify_signature(
    signature: dict[str, Any],
    policy: dict[str, Any],
    *,
    mode: str = "production",
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Classify one signature and decide whether it passes for *mode*.

    ``dev`` accepts a purpose-built DEVELOPMENT ONLY signature; ``production`` accepts a
    publicly trusted signature from the expected publisher only. This mirrors the
    PowerShell verifier's rules so the plugin and the release gate cannot disagree.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    dev = policy.get("development") or {}
    production = policy.get("production") or {}
    dev_subject = str(dev.get("certificateSubject") or "")
    dev_thumbs = {str(t).upper() for t in dev.get("thumbprints") or []}
    prod_prefix = str(production.get("expectedCertificateSubjectPrefix") or "")
    min_days = int(production.get("minimumRemainingValidityDays") or 30)

    result: dict[str, Any] = {
        "classification": UNKNOWN,
        "pass": False,
        "problems": [],
        "warnings": [],
        "signerSubject": signature.get("subject"),
        "signerThumbprint": signature.get("thumbprint"),
        "signerNotAfter": signature.get("notAfter"),
        "timestamped": bool(signature.get("timestamped")),
        "selfSigned": None,
        "development": False,
    }
    problems: list[str] = result["problems"]
    warnings: list[str] = result["warnings"]

    if not signature.get("available"):
        result["classification"] = UNKNOWN
        problems.append(signature.get("reason") or "signature could not be read on this platform")
        return result

    status = str(signature.get("status") or "")
    subject = str(signature.get("subject") or "")
    issuer = str(signature.get("issuer") or "")
    thumb = str(signature.get("thumbprint") or "").upper()
    message = str(signature.get("statusMessage") or "")
    result["selfSigned"] = bool(subject) and subject == issuer
    result["development"] = (subject == dev_subject) or (thumb in dev_thumbs) or (DEV_MARKER in subject)

    if status == "NotSigned" or not subject:
        result["classification"] = UNSIGNED
        return result
    if status == "HashMismatch" or "0xc000a000" in message.lower():
        result["classification"] = TAMPERED
        problems.append("the file changed after it was signed")
        return result

    not_after = _parse_time(signature.get("notAfter"))
    expired = bool(not_after and not_after <= now)
    expiring = bool(not_after and not expired and (not_after - now).days <= min_days)

    if result["development"] or result["selfSigned"]:
        result["classification"] = EXPIRED if expired else DEV_SIGNED
        if expired:
            problems.append("the development certificate has expired")
        elif status == "Valid":
            warnings.append("signed with a self-signed development identity (locally trusted)")
        else:
            warnings.append("signed with a self-signed development identity (untrusted root by design)")
    elif expired:
        result["classification"] = EXPIRED
        problems.append("the signing certificate has expired")
    elif status == "Valid":
        if mode == "production" and prod_prefix and not subject.startswith(prod_prefix):
            result["classification"] = WRONG_PUBLISHER
            problems.append(f"signer does not match the expected publisher ({prod_prefix}*)")
        else:
            result["classification"] = SIGNED
    elif status in ("UnknownError", "NotTrusted", "Incompatible"):
        result["classification"] = UNTRUSTED
        problems.append("the signature does not chain to a publicly trusted root")
    else:
        result["classification"] = INVALID
        problems.append(f"signature status: {status}")

    if result["classification"] == SIGNED and expiring:
        result["classification"] = EXPIRING
        warnings.append(f"certificate expires in {(not_after - now).days} day(s)")
    if not result["timestamped"]:
        if mode == "production" and production.get("requireTimestamp"):
            problems.append("signature is not timestamped (required in production)")
        else:
            warnings.append("signature is not timestamped")

    if mode == "dev":
        result["pass"] = result["classification"] in (SIGNED, DEV_SIGNED, EXPIRING, WRONG_PUBLISHER) and not problems
    else:
        result["pass"] = result["classification"] == SIGNED and not problems
        if result["development"]:
            result["pass"] = False
            problems.append("a DEVELOPMENT ONLY certificate can never sign a production artifact")
        if result["selfSigned"]:
            result["pass"] = False
            problems.append("a self-signed certificate can never sign a production artifact")
    return result


def verify_artifact(
    path: str | Path,
    policy: dict[str, Any],
    *,
    mode: str = "production",
    now: dt.datetime | None = None,
    signature: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify one artifact for a mode. ``signature`` is injectable for tests."""
    target = Path(path)
    suffix = target.suffix.lower()
    store_exts = set((policy.get("artifacts") or {}).get("storeUpload", {}).get("extensions") or [])
    store_exts |= {".msixupload", ".appxupload"}
    report: dict[str, Any] = {
        "path": str(target),
        "file": target.name,
        "kind": "storeUpload" if suffix in store_exts else "direct",
        "mode": mode,
        "manifest": None,
        "classification": UNKNOWN,
        "pass": False,
        "problems": [],
        "warnings": [],
    }
    if suffix in store_exts or suffix in (".msix", ".msixbundle", ".appx", ".appxbundle"):
        report["manifest"] = read_appx_manifest(target)
    if report["kind"] == "storeUpload" or (suffix in store_exts):
        store_cn = (policy.get("publisher") or {}).get("storePublisherCn")
        if not store_cn:
            report["classification"] = STORE_UNVERIFIED
            report["problems"].append(
                "no verified Partner Center publisher CN is recorded for this publisher"
            )
            return report
        manifest = report["manifest"]
        if not manifest:
            report["classification"] = STORE_INVALID
            report["problems"].append("the package has no readable AppxManifest.xml")
            return report
        if manifest.get("publisher") != store_cn:
            report["classification"] = STORE_INVALID
            report["problems"].append("manifest Publisher does not match the Partner Center publisher")
            return report
        prefixes = (policy.get("publisher") or {}).get("packageIdentityPrefixes") or []
        if prefixes and not any(str(manifest.get("name") or "").startswith(str(p)) for p in prefixes):
            report["classification"] = STORE_INVALID
            report["problems"].append("manifest Identity Name does not use the publisher prefix")
            return report
        report["classification"] = STORE_OK
        report["pass"] = True
        return report

    sig = signature if signature is not None else read_authenticode_signature(target)
    classified = classify_signature(sig, policy, mode=mode, now=now)
    report.update(
        {
            "classification": classified["classification"],
            "pass": classified["pass"],
            "problems": list(classified["problems"]),
            "warnings": list(classified["warnings"]),
            "signerSubject": classified.get("signerSubject"),
            "signerNotAfter": classified.get("signerNotAfter"),
            "timestamped": classified.get("timestamped"),
        }
    )
    manifest = report.get("manifest")
    if manifest:
        prefixes = (policy.get("publisher") or {}).get("packageIdentityPrefixes") or []
        if prefixes and not any(str(manifest.get("name") or "").startswith(str(p)) for p in prefixes):
            report["warnings"].append("package Identity Name does not use the publisher prefix")
    return report


def discover_artifacts(project_dir: str | Path, *, limit: int = 4) -> list[Path]:
    """The newest built artifacts in the conventional output folders (bounded scan)."""
    root = Path(project_dir)
    found: list[Path] = []
    for rel in _ARTIFACT_DIRS:
        base = root / rel
        if not base.is_dir():
            continue
        try:
            for entry in base.rglob("*"):
                if entry.is_file() and entry.suffix.lower() in _ARTIFACT_SUFFIXES:
                    found.append(entry)
        except OSError:
            continue
    found.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    return found[:limit]


# ── aggregate status ─────────────────────────────────────────────────────────


def signing_status(
    project_dir: str | Path,
    *,
    policy_path: str | Path | None = None,
    mode: str = "production",
    now: dt.datetime | None = None,
    verify: bool = True,
) -> dict[str, Any]:
    """Everything the NAVIG OS signing surface shows, for one project folder."""
    root = Path(project_dir).resolve()
    status: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "tool": "navig-msstore signing",
        "generatedUtc": (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).isoformat(),
        "project": str(root),
        "platform": platform.system(),
        "policy": None,
        "identity": None,
        "certificates": [],
        "artifacts": [],
        "readiness": {"state": "NO_POLICY", "blockers": [], "warnings": []},
        "store": {
            "signer": "partner-center",
            "note": "The Microsoft Store re-signs MSIX uploads at ingestion; do not Authenticode-sign a .msixupload.",
        },
    }
    path = Path(policy_path) if policy_path else find_policy(root)
    if not path or not path.is_file():
        status["readiness"]["blockers"].append("no signing policy in this project")
        return status
    policy = load_policy(path)
    if not policy:
        status["readiness"]["state"] = "INVALID_POLICY"
        status["readiness"]["blockers"].append(f"signing policy is unreadable: {path}")
        return status

    production = policy.get("production") or {}
    status["policy"] = {
        "path": str(path),
        "domain": policy.get("domain"),
        "enforced": bool(production.get("enforced")),
        "schemaVersion": policy.get("schemaVersion"),
    }
    status["identity"] = discover_identity(root, policy)
    status["certificates"] = certificate_inventory(policy, now=now)
    warnings: list[str] = status["readiness"]["warnings"]
    blockers: list[str] = status["readiness"]["blockers"]

    if not production.get("enforced"):
        warnings.append("production signing is not enforced yet (CONFIGURED — CERTIFICATE REQUIRED)")
    for cert in status["certificates"]:
        if cert.get("expired"):
            blockers.append(f"certificate expired: {cert.get('subject')}")
        elif cert.get("remainingDays") is not None and cert["remainingDays"] <= 30:
            warnings.append(
                f"certificate expires in {cert['remainingDays']} day(s): {cert.get('subject')}"
            )

    store_id = (status["identity"] or {}).get("storeProductId")
    publisher_cn = (status["identity"] or {}).get("publisherCN") or ""
    if store_id and (not publisher_cn or "EXAMPLE" in publisher_cn.upper() or "REPLACE" in publisher_cn.upper()):
        blockers.append("Store product is set but the Publisher CN is missing or a placeholder")
    if not store_id:
        warnings.append("no Partner Center Store product identity in store/identity.json")

    artifacts = discover_artifacts(root) if verify else []
    for artifact in artifacts:
        status["artifacts"].append(verify_artifact(artifact, policy, mode=mode, now=now))
    if not verify:
        status["artifacts"] = [{"path": str(a), "file": a.name, "classification": "NOT_INSPECTED"} for a in discover_artifacts(root)]

    dev_in_release = [a for a in status["artifacts"] if a.get("classification") == DEV_SIGNED]
    for artifact in dev_in_release:
        blockers.append(f"development signature on a release artifact: {artifact.get('file')}")
    unsigned_direct = [
        a
        for a in status["artifacts"]
        if a.get("kind") == "direct" and a.get("classification") == UNSIGNED
    ]

    if blockers:
        status["readiness"]["state"] = "BLOCKED"
    elif production.get("enforced") and unsigned_direct:
        status["readiness"]["state"] = "BLOCKED"
        blockers.extend(f"unsigned direct download: {a.get('file')}" for a in unsigned_direct)
    elif status["artifacts"] and all(a.get("pass") for a in status["artifacts"]):
        status["readiness"]["state"] = SIGNED
    elif unsigned_direct:
        status["readiness"]["state"] = "CONFIGURED_CERTIFICATE_REQUIRED"
    else:
        status["readiness"]["state"] = "NOT_VERIFIED"
    return status


def cached_status(project_dir: str | Path, *, mode: str = "production") -> dict[str, Any]:
    """30-second cache for the Projects hub (the card runs for many projects)."""
    key = f"{Path(project_dir).resolve()}|{mode}"
    now = time.monotonic()
    hit = _STATUS_CACHE.get(key)
    if hit and now - hit[0] < _STATUS_TTL:
        return hit[1]
    value = signing_status(project_dir, mode=mode)
    _STATUS_CACHE[key] = (now, value)
    return value
