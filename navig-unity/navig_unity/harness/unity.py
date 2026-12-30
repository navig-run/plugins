"""Unity editor discovery, batch tests, batch builds, and the isolated build workspace."""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from .core import Context, HarnessError, Report, env_get, read_json, run, sha256_file, tool_command

DEFAULT_BUILD_METHOD = "Navig.Presence.EditorTools.PresenceBuild.Build"


# ---- discovery ---------------------------------------------------------------------------


def hub_roots(env: dict[str, str]) -> list[Path]:
    roots: list[Path] = []
    appdata = env.get("APPDATA")
    if appdata:
        secondary = read_json(Path(appdata) / "UnityHub" / "secondaryInstallPath.json")
        if isinstance(secondary, str) and secondary:
            roots.append(Path(secondary))
    bases = [base for base in (env_get(env, "ProgramFiles"), env_get(env, "ProgramW6432")) if base]
    if not bases and os.name == "nt":
        bases = ["C:/Program Files"]   # only when the environment does not say where programs live
    for base in bases:
        roots.append(Path(base) / "Unity" / "Hub" / "Editor")
    roots.append(Path("/Applications/Unity/Hub/Editor"))
    roots.append(Path.home() / "Unity" / "Hub" / "Editor")
    seen: list[Path] = []
    for root in roots:
        if root not in seen:
            seen.append(root)
    return seen


def editor_executable(install: Path) -> Path:
    if os.name == "nt":
        return install / "Editor" / "Unity.exe"
    mac = install / "Unity.app" / "Contents" / "MacOS" / "Unity"
    return mac if mac.exists() else install / "Editor" / "Unity"


def find_editor(ctx: Context) -> dict[str, Any]:
    """Finds the pinned editor. Order: PRESENCE_UNITY_CMD, local override, Unity Hub installs."""
    version = ctx.config["unity_version"]
    override = tool_command(ctx, "PRESENCE_UNITY_CMD", None)
    if override:
        return {"command": override, "version": version, "source": "PRESENCE_UNITY_CMD", "install": None}
    local = ctx.local().get("unity_path")
    if local and Path(local).exists():
        exe = Path(local)
        return {"command": [str(exe)], "version": version, "source": "local.json", "install": exe.parent.parent}
    installed: list[str] = []
    for root in hub_roots(ctx.env):
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            exe = editor_executable(child)
            if not exe.exists():
                continue
            installed.append(child.name)
            if child.name == version:
                return {"command": [str(exe)], "version": version, "source": "Unity Hub", "install": child}
    # An editor installed by the Unity CLI can live anywhere; ask the CLI where.
    from .. import toolchain
    located = toolchain.editor_executable(version, ctx.env)
    if located is not None:
        install = located.parent.parent if located.parent.name == "Editor" else located.parent
        return {"command": [str(located)], "version": version, "source": "Unity CLI", "install": install}
    changeset = ctx.config.get("unity_changeset")
    hint = (f"run: navig unity install   (Unity {version} with Android Build Support: OpenJDK, SDK & NDK tools"
            + (f", changeset {changeset}" if changeset else "") + "), "
            "or point at an existing editor: navig unity doctor --unity-path <path to Unity.exe>")
    if installed:
        hint = f"found other editors ({', '.join(installed)}) but the project is pinned to {version}; " + hint
    raise HarnessError(f"Unity {version} is not installed", hint, status="blocked")


def android_support(install: Path | None) -> dict[str, bool]:
    if install is None:
        return {"player": True, "sdk": True, "ndk": True, "jdk": True}   # a substituted editor command
    base = install / "Editor" / "Data" / "PlaybackEngines" / "AndroidPlayer"
    return {"player": base.is_dir(), "sdk": (base / "SDK").is_dir(), "ndk": (base / "NDK").is_dir(), "jdk": (base / "OpenJDK").is_dir()}


def license_present(env: dict[str, str]) -> bool | None:
    """True: a licence is active. False: Unity's CLI says none is. None: it cannot be determined.
    The Unity CLI is the authority; files on disk are only a fallback when the CLI is absent,
    because a leftover licence folder does not mean a licence is active."""
    from .. import toolchain
    if toolchain.cli_path(env) is not None:
        try:
            return bool(toolchain.licenses(env))
        except toolchain.ToolchainError:
            return None
    candidates = []
    if env_get(env, "ProgramData"):
        candidates.append(Path(env_get(env, "ProgramData")) / "Unity" / "Unity_lic.ulf")
    candidates += [Path.home() / ".local/share/unity3d/Unity/Unity_lic.ulf", Path("/Library/Application Support/Unity/Unity_lic.ulf")]
    return True if any(candidate.is_file() for candidate in candidates) else None


def project_locked(project: Path) -> bool:
    """True when a Unity editor has this project open."""
    lock = project / "Temp" / "UnityLockfile"
    if not lock.exists():
        return False
    if os.name != "nt":
        return True
    try:
        with open(lock, "r+b"):
            return False   # a stale lockfile nobody holds
    except OSError:
        return True


# ---- isolated build workspace ------------------------------------------------------------

_SYNC_DIRS = ("Assets", "Packages", "ProjectSettings")


def sync_workspace(ctx: Context, source: Path) -> tuple[Path, dict[str, int]]:
    """Mirrors the current working tree (including uncommitted and new files) into a private
    project folder that keeps its own Library. The editor's project is only read, never locked,
    modified or closed."""
    target = ctx.state_dir / "build-workspace" / "unity"
    stats = {"copied": 0, "removed": 0, "kept": 0}
    for name in _SYNC_DIRS:
        src_root, dst_root = source / name, target / name
        wanted: set[Path] = set()
        if src_root.is_dir():
            for path in src_root.rglob("*"):
                if not path.is_file():
                    continue
                rel = path.relative_to(src_root)
                wanted.add(rel)
                dst = dst_root / rel
                try:
                    st = path.stat()
                    if dst.exists() and dst.stat().st_size == st.st_size and int(dst.stat().st_mtime) == int(st.st_mtime):
                        stats["kept"] += 1
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, dst)
                    stats["copied"] += 1
                except OSError as exc:
                    raise HarnessError(f"could not copy {path}: {exc}", "close the program holding the file and retry")
        if dst_root.is_dir():
            for path in sorted(dst_root.rglob("*"), reverse=True):
                rel = path.relative_to(dst_root)
                if path.is_file() and rel not in wanted:
                    path.unlink()
                    stats["removed"] += 1
                elif path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
    return target, stats


def build_project(ctx: Context, report: Report) -> Path:
    """The project the batch editor will open: the real one, or the mirror when an editor has it open."""
    project = ctx.project
    if not project_locked(project):
        return project
    started = time.monotonic()
    workspace, stats = sync_workspace(ctx, project)
    report.step("workspace", "passed", time.monotonic() - started,
                f"the Unity editor has the project open; building a mirror of the working tree ({stats['copied']} copied, {stats['removed']} removed)")
    return workspace


# ---- tests -------------------------------------------------------------------------------


def parse_nunit_xml(path: Path) -> dict[str, Any]:
    """Counts from an NUnit 3 result file. Raises when the file is missing or says nothing ran."""
    if not path.is_file():
        raise HarnessError("the test run produced no result file", "open the Unity log: compile errors stop tests before they start")
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise HarnessError(f"the test result file is not valid XML ({exc})", "the editor was probably interrupted; run the tests again")
    run_node = root if root.tag == "test-run" else root.find(".//test-run")
    if run_node is None:
        raise HarnessError("the test result file has no test-run element")
    total = int(run_node.get("total", "0"))
    failed = int(run_node.get("failed", "0"))
    passed = int(run_node.get("passed", "0"))
    failures = []
    for case in root.iter("test-case"):
        if case.get("result") == "Failed":
            message = case.findtext("failure/message") or ""
            failures.append({"name": case.get("fullname") or case.get("name"), "message": message.strip()[:400]})
    return {"total": total, "passed": passed, "failed": failed, "failures": failures}


def run_unity_tests(ctx: Context, report: Report, editor: dict[str, Any], project: Path) -> bool:
    results = report.log_path("unity-tests.xml")
    log = report.log_path("unity-tests.log")
    argv = editor["command"] + ["-batchmode", "-projectPath", str(project), "-runTests", "-testPlatform", "EditMode",
                                "-testResults", str(results), "-logFile", str(log)]
    res = run(argv, timeout=ctx.timeout("unity_tests"), env=ctx.env)
    if res.timed_out:
        report.step("unity-tests", "failed", res.seconds, f"timed out after {ctx.timeout('unity_tests')} s", "see the Unity log", log)
        return False
    try:
        counts = parse_nunit_xml(results)   # the exit code alone is not trusted; the result file is
    except HarnessError as exc:
        report.step("unity-tests", "failed", res.seconds, f"{exc} (exit {res.code})", exc.hint or first_compile_error(log), log)
        return False
    return _report_tests(report, "unity-tests", counts, res.seconds, log)


def run_core_tests(ctx: Context, report: Report) -> bool:
    """The engine-free core, compiled and tested with the .NET SDK. Needs no Unity."""
    if not ctx.config.get("dotnet_tests"):
        return True   # this project has no engine-free test project
    dotnet = tool_command(ctx, "PRESENCE_DOTNET_CMD", ["dotnet"])
    project = ctx.repo / ctx.config["dotnet_tests"]
    results_dir = report.dir / "dotnet"
    log = report.log_path("core-tests.log")
    argv = dotnet + ["test", str(project), "--nologo", "--logger", "trx;LogFileName=core.trx", "--results-directory", str(results_dir)]
    res = run(argv, timeout=ctx.timeout("dotnet_tests"), env=ctx.env, log=log)
    if res.code == 127:
        report.step("core-tests", "blocked", res.seconds, "the .NET SDK is not installed", "install the .NET 8 SDK (winget install Microsoft.DotNet.SDK.8)", log)
        return False
    if res.timed_out:
        report.step("core-tests", "failed", res.seconds, "timed out", "", log)
        return False
    trx = results_dir / "core.trx"
    try:
        counts = parse_trx(trx)
    except HarnessError as exc:
        detail = next((line.strip() for line in res.output.splitlines() if ": error " in line), str(exc))
        report.step("core-tests", "failed", res.seconds, detail, "fix the compile error shown in the log", log)
        return False
    return _report_tests(report, "core-tests", counts, res.seconds, log)


def parse_trx(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise HarnessError("the test run produced no result file")
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise HarnessError(f"unreadable result file ({exc})")
    ns = {"t": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else {}
    counters = root.find(".//t:Counters", ns) if ns else root.find(".//Counters")
    if counters is None:
        raise HarnessError("the result file has no counters")
    failures = []
    for result in (root.iterfind(".//t:UnitTestResult", ns) if ns else root.iterfind(".//UnitTestResult")):
        if result.get("outcome") == "Failed":
            message = result.find(".//t:Message", ns) if ns else result.find(".//Message")
            failures.append({"name": result.get("testName"), "message": ((message.text or "") if message is not None else "").strip()[:400]})
    return {"total": int(counters.get("total", "0")), "passed": int(counters.get("passed", "0")),
            "failed": int(counters.get("failed", "0")), "failures": failures}


def _report_tests(report: Report, name: str, counts: dict[str, Any], seconds: float, log: Path) -> bool:
    summary = f"{counts['passed']} passed, {counts['failed']} failed, {counts['total']} total"
    if counts["total"] == 0:
        # A run that discovered nothing proves nothing: never green.
        report.step(name, "failed", seconds, "0 tests were discovered", "check the test assembly definitions and filters", log)
        return False
    if counts["failed"] or counts["passed"] != counts["total"]:
        first = counts["failures"][0] if counts["failures"] else {"name": "?", "message": ""}
        report.step(name, "failed", seconds, f"{summary}; first: {first['name']}: {first['message']}", "", log)
        return False
    report.step(name, "passed", seconds, summary, log=log)
    return True


_COMPILE_ERROR = re.compile(r"^(.*\(\d+,\d+\): error CS\d+: .*)$", re.MULTILINE)


def first_compile_error(log: Path) -> str:
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = _COMPILE_ERROR.search(text)
    return match.group(1).strip() if match else ""


# ---- build -------------------------------------------------------------------------------


def run_unity_build(ctx: Context, report: Report, editor: dict[str, Any], project: Path, profile_name: str) -> dict[str, Any] | None:
    """Builds the APK and returns its verified description, or None after reporting the failure."""
    profile = ctx.profile(profile_name)
    output = ctx.repo / profile["output"]
    output.parent.mkdir(parents=True, exist_ok=True)
    build_id = report.run_id
    log = report.log_path("unity-build.log")
    result_file = report.log_path("unity-build.json")
    previous_hash = sha256_file(output) if output.exists() else None
    staged = output.with_suffix(".building.apk")
    if staged.exists():
        staged.unlink()

    argv = editor["command"] + ["-batchmode", "-quit", "-projectPath", str(project), "-buildTarget", "Android",
                                "-executeMethod", ctx.config.get("build_method", DEFAULT_BUILD_METHOD), "-logFile", str(log),
                                "-presenceProfile", profile_name, "-presenceOutput", str(staged),
                                "-presenceReport", str(result_file), "-presenceBuildId", build_id]
    started_wall = time.time()
    res = run(argv, timeout=ctx.timeout("unity_build"), env=ctx.env)

    def fail(detail: str, hint: str = "") -> None:
        if staged.exists():
            staged.unlink()
        report.step("build", "failed", res.seconds, detail, hint or "open the Unity log named in the report", log)

    if res.timed_out:
        fail(f"the editor did not finish within {ctx.timeout('unity_build')} s and was stopped")
        return None
    compile_error = first_compile_error(log)
    if compile_error:
        fail("compile error: " + compile_error, "fix the script error, then build again")
        return None
    # The editor's own verdict for THIS run. A log or report left by an earlier green build is
    # recognised by its build id and never accepted.
    verdict = read_json(result_file)
    if not isinstance(verdict, dict) or verdict.get("build_id") != build_id:
        fail(f"the editor exited with code {res.code} without reporting on build {build_id}",
             "the build method did not run to the end: look for the first error in the Unity log")
        return None
    if verdict.get("result") != "Succeeded":
        fail(f"the build {str(verdict.get('result', 'failed')).lower()}: {verdict.get('message') or 'no message'}")
        return None
    if res.code != 0:
        fail(f"the editor reported success but exited with code {res.code}")
        return None
    if not staged.is_file() or staged.stat().st_size == 0:
        fail("the build reported success but produced no APK")
        return None
    if staged.stat().st_mtime < started_wall - 2:
        fail("the APK is older than this build (stale output)")
        return None

    try:
        facts = inspect_apk(staged)
    except HarnessError as exc:
        fail(str(exc), exc.hint)
        return None
    expected_id = ctx.config["application_id"]
    problems = []
    if verdict.get("application_id") != expected_id:
        problems.append(f"application id is {verdict.get('application_id')!r}, expected {expected_id!r}")
    if "arm64-v8a" not in facts["abis"]:
        problems.append(f"no arm64-v8a libraries (found: {', '.join(facts['abis']) or 'none'})")
    if facts["abis"] and set(facts["abis"]) - {"arm64-v8a"}:
        problems.append(f"unexpected extra ABIs: {', '.join(sorted(set(facts['abis']) - {'arm64-v8a'}))}")
    if bool(verdict.get("development")) != bool(profile["development"]):
        problems.append(f"development flag is {verdict.get('development')}, the profile wants {profile['development']}")
    if facts["build_id"] not in (None, build_id):
        problems.append(f"the APK carries build id {facts['build_id']}, not {build_id}")
    if problems:
        fail("; ".join(problems))
        return None

    os.replace(staged, output)   # the last known good APK is replaced only by a verified one
    apk = {"path": str(output), "sha256": sha256_file(output), "bytes": output.stat().st_size, "application_id": expected_id,
           "abis": facts["abis"], "development": bool(verdict.get("development")), "build_id": build_id, "profile": profile_name,
           "unity_version": verdict.get("unity_version"), "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if previous_hash == apk["sha256"]:
        apk["note"] = "identical to the previous APK"
    from .core import write_json
    write_json(output.with_suffix(".json"), apk)
    report.data["apk"] = apk
    report.step("build", "passed", res.seconds, f"{output.name} {apk['bytes'] / 1e6:.1f} MB sha256 {apk['sha256'][:12]}", log=log)
    return apk


def inspect_apk(path: Path) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            abis = sorted({name.split("/")[1] for name in names if name.startswith("lib/") and name.count("/") >= 2})
            build_id = None
            for name in names:
                if name.endswith("PresenceBuildInfo.json"):
                    try:
                        build_id = json.loads(archive.read(name).decode("utf-8")).get("build_id")
                    except (ValueError, UnicodeDecodeError):
                        build_id = None
            if "AndroidManifest.xml" not in names:
                raise HarnessError("the output is not an Android package (no AndroidManifest.xml)")
            return {"abis": abis, "build_id": build_id}
    except zipfile.BadZipFile:
        raise HarnessError("the output file is not a valid APK archive", "the build was interrupted; build again")


def last_good_apk(ctx: Context, profile_name: str) -> dict[str, Any] | None:
    output = ctx.repo / ctx.profile(profile_name)["output"]
    facts = read_json(output.with_suffix(".json"))
    if not isinstance(facts, dict) or not output.is_file():
        return None
    if sha256_file(output) != facts.get("sha256"):
        return None   # the file on disk is not the one that was verified
    return facts
