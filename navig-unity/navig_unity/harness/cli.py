"""The harness engine: change detection, the build pipeline and every command. Standard library only."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import assets
from . import device as dev
from . import unity
from .core import Context, HarnessError, Report, free_gb, load_context, read_json, run, tool_command, write_json

# ---- change detection --------------------------------------------------------------------


def scan(ctx: Context, roots: list[str]) -> dict[str, tuple[int, int]]:
    """relative path -> (mtime_ns, size) for every watched input, generated folders excluded."""
    watch = ctx.config["watch"]
    ignore_dirs, ignore_files = set(watch["ignore_dirs"]), set(watch["ignore_files"])
    found: dict[str, tuple[int, int]] = {}

    def add(path: Path) -> None:
        if path.name in ignore_files:
            return
        try:
            st = path.stat()
        except OSError:
            return   # deleted between listing and stat: it simply is not there
        found[path.relative_to(ctx.repo).as_posix()] = (st.st_mtime_ns, st.st_size)

    def walk(folder: Path) -> None:
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.is_dir():
                if entry.name not in ignore_dirs:
                    walk(entry)
            else:
                add(entry)

    for root in roots:
        path = ctx.repo / root
        if path.is_dir():
            walk(path)
        elif path.is_file():
            add(path)
    return found


def changed_paths(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> list[str]:
    return sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))


def classify(ctx: Context, paths: list[str]) -> str | None:
    """'apk' when anything that ends up in the APK changed, 'host' for harness/test-only edits."""
    if not paths:
        return None
    apk_roots = [root.rstrip("/") for root in ctx.config["watch"]["apk_inputs"]]
    for path in paths:
        if any(path == root or path.startswith(root + "/") for root in apk_roots):
            return "apk"
    return "host"


def inputs_hash(ctx: Context, profile: str) -> str:
    """Identity of everything a build depends on: file contents, the pinned editor and the profile."""
    digest = hashlib.sha256()
    digest.update(json.dumps({"unity": ctx.config["unity_version"], "profile": profile, "settings": ctx.profile(profile),
                              "app": ctx.config["application_id"]}, sort_keys=True).encode())
    for rel in sorted(scan(ctx, ctx.config["watch"]["apk_inputs"])):
        digest.update(rel.encode())
        try:
            digest.update(hashlib.sha256((ctx.repo / rel).read_bytes()).digest())
        except OSError:
            digest.update(b"<gone>")
    return digest.hexdigest()


class ChangeQueue:
    """Debounces save bursts and serialises jobs. Edits that arrive while a job runs collapse into
    exactly one trailing job. Pure logic: time is passed in, so it is tested without sleeping."""

    def __init__(self, debounce_s: float):
        self.debounce_s = debounce_s
        self.pending: str | None = None      # strongest pending kind: 'apk' beats 'host'
        self.last_change = 0.0
        self.running = False

    def on_change(self, kind: str | None, now: float) -> None:
        if kind is None:
            return
        if self.pending != "apk":
            self.pending = kind
        self.last_change = now

    def next_job(self, now: float) -> str | None:
        if self.running or self.pending is None or now - self.last_change < self.debounce_s:
            return None
        kind, self.pending, self.running = self.pending, None, True
        return kind

    def job_finished(self) -> None:
        self.running = False


# ---- pipeline ----------------------------------------------------------------------------


def harness_tests(ctx: Context, report: Report) -> bool:
    """The harness's own tests, when it runs from a source checkout (an installed wheel ships none)."""
    package = Path(__file__).resolve().parents[2]
    tests = package / "tests"
    if not tests.is_dir():
        return True
    log = report.log_path("harness-tests.log")
    python = tool_command(ctx, "PRESENCE_PYTHON_CMD", [sys.executable])
    env = dict(ctx.env)
    env["PYTHONPATH"] = str(package) + os.pathsep + env.get("PYTHONPATH", "")
    res = run(python + ["-m", "unittest", "discover", "-s", str(tests), "-t", str(package)],
              timeout=600, env=env, log=log, cwd=package)
    match = re.search(r"Ran (\d+) tests?", res.output)
    total = int(match.group(1)) if match else 0
    if res.code == 0 and total > 0 and re.search(r"^OK\b", res.output, re.MULTILINE):
        report.step("harness-tests", "passed", res.seconds, f"{total} passed", log=log)
        return True
    detail = "0 tests were discovered" if total == 0 and res.code == 0 else (re.findall(r"^(?:FAIL|ERROR): .*$", res.output, re.MULTILINE) or [f"exit {res.code}"])[0]
    report.step("harness-tests", "failed", res.seconds, detail, "", log)
    return False


def contract_checks(ctx: Context, report: Report) -> bool:
    """Portable consistency checks: the tool schema matches the dispatcher, fixtures parse,
    and every Unity asset has exactly one .meta with a unique GUID."""
    started = time.monotonic()
    problems: list[str] = []
    contracts = ctx.config.get("contracts") or {}
    code_tools: list[str] = []
    fixtures: list[Path] = []
    if contracts.get("tool_source") and contracts.get("schema"):
        source = (ctx.repo / contracts["tool_source"]).read_text(encoding="utf-8")
        block = re.search(r"ToolNames\s*=\s*\{(.*?)\};", source, re.DOTALL)
        code_tools = sorted(re.findall(r'"([a-z_]+)"', block.group(1))) if block else []
        schema = read_json(ctx.repo / contracts["schema"])
        schema_tools = sorted((schema or {}).get("properties", {}).get("tool", {}).get("enum", []))
        if not code_tools:
            problems.append("could not read the tool list from " + contracts["tool_source"])
        elif code_tools != schema_tools:
            problems.append(f"tool schema and dispatcher disagree: only in code {sorted(set(code_tools) - set(schema_tools))}, only in schema {sorted(set(schema_tools) - set(code_tools))}")
        problems += vocabulary_problems(ctx, contracts, schema or {})
    if contracts.get("fixtures"):
        fixtures = sorted((ctx.repo / contracts["fixtures"]).glob("*.json"))
        if len(fixtures) < int(contracts.get("min_fixtures", 1)):
            problems.append(f"expected at least {contracts.get('min_fixtures', 1)} replay fixtures in {contracts['fixtures']}")
    for fixture in fixtures:
        if not isinstance(read_json(fixture), dict):
            problems.append(f"{fixture.name} is not valid JSON")
    problems += meta_problems(ctx)
    if problems:
        report.step("contracts", "failed", time.monotonic() - started, problems[0] + (f" (+{len(problems) - 1} more)" if len(problems) > 1 else ""))
        return False
    report.step("contracts", "passed", time.monotonic() - started, f"{len(code_tools)} tools, {len(fixtures)} fixtures, metas consistent")
    return True


def vocabulary_problems(ctx: Context, contracts: dict, schema: dict) -> list[str]:
    """The closed word lists (shapes, materials, modes, themes) are written twice: in the
    code that enforces them and in the schema other tools read. A word in only one of them is
    a thing the app accepts and nobody is told about, or the reverse."""
    lists = contracts.get("vocabulary") or {}
    if not lists:
        return []
    path = ctx.repo / contracts.get("vocabulary_source", "")
    if not path.is_file():
        return [f"vocabulary source {contracts.get('vocabulary_source')!r} does not exist"]
    source = path.read_text(encoding="utf-8")
    problems: list[str] = []
    for field, definition in sorted(lists.items()):
        block = re.search(r"string\[\]\s+" + re.escape(field) + r"\s*=\s*\{(.*?)\};", source, re.DOTALL)
        in_code = sorted(re.findall(r'"([a-z_]+)"', block.group(1))) if block else []
        in_schema = sorted(schema.get("$defs", {}).get(definition, {}).get("enum", []))
        if not in_code:
            problems.append(f"could not read Vocabulary.{field} from {contracts['vocabulary_source']}")
        elif in_code != in_schema:
            problems.append(
                f"{definition} list differs between code and schema: only in code {sorted(set(in_code) - set(in_schema))}, "
                f"only in schema {sorted(set(in_schema) - set(in_code))}"
            )
    return problems


def meta_problems(ctx: Context) -> list[str]:
    problems: list[str] = []
    guids: dict[str, str] = {}
    ignore = set(ctx.config["watch"]["ignore_dirs"])
    ignore_files = set(ctx.config["watch"]["ignore_files"])
    for root_name in ("Assets", "Packages"):
        root = ctx.project / root_name
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(ctx.project)
            if any(part in ignore for part in rel.parts) or path.name.startswith(".") or path.name in ignore_files or (path.parent == root and root_name == "Packages"):
                continue   # generated stamps, and manifest.json / packages-lock.json, have no meta
            if path.suffix == ".meta":
                if not path.with_suffix("").exists():
                    problems.append(f"orphan meta: {rel.as_posix()}")
                match = re.search(r"^guid: ([0-9a-f]{32})$", path.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
                if not match:
                    problems.append(f"meta without a guid: {rel.as_posix()}")
                elif match.group(1) in guids:
                    problems.append(f"duplicate guid in {rel.as_posix()} and {guids[match.group(1)]}")
                else:
                    guids[match.group(1)] = rel.as_posix()
            elif not Path(str(path) + ".meta").exists():
                problems.append(f"missing meta: {rel.as_posix()}")
    return problems


def pipeline(ctx: Context, report: Report, *, profile: str, deploy: bool, serial: str | None, force: bool,
             unity_tests: bool = True) -> dict[str, Any]:
    """test -> build -> install -> launch -> smoke. Each stage runs only if the one before it passed."""
    outcome: dict[str, Any] = {"apk": None, "deploy": "skipped"}
    if not unity.run_core_tests(ctx, report):
        return outcome
    try:
        editor = unity.find_editor(ctx)
    except HarnessError as exc:
        report.step("unity", exc.status, 0, str(exc), exc.hint)
        return outcome

    fingerprint = inputs_hash(ctx, profile)
    cached = unity.last_good_apk(ctx, profile)
    if cached and not force and cached.get("inputs_hash") == fingerprint:
        report.data["apk"] = cached
        report.step("build", "skipped", 0, f"inputs unchanged since build {cached['build_id']}; reusing the verified APK (use --force to rebuild)")
        apk = cached
    else:
        # A build without its pinned art would succeed and ship a different-looking app, so
        # whatever is missing is fetched first (the files are pinned by size and MD5).
        if not assets.ensure(ctx, report):
            return outcome
        project = unity.build_project(ctx, report)
        if unity_tests and not unity.run_unity_tests(ctx, report, editor, project):
            return outcome
        apk = unity.run_unity_build(ctx, report, editor, project, profile)
        if apk is None:
            return outcome
        apk["inputs_hash"] = fingerprint
        write_json(Path(apk["path"]).with_suffix(".json"), apk)
    outcome["apk"] = apk

    if not deploy:
        return outcome
    if serial is None and not ctx.local().get("serial"):
        try:
            target = dev.select_device(ctx, None)
        except HarnessError as exc:
            report.step("deploy", "skipped", 0, f"no target headset ({exc}); the APK was built but not deployed", exc.hint)
            return outcome
    else:
        try:
            target = dev.select_device(ctx, serial)
        except HarnessError:
            # A Unity build restarts the adb server; the headset can be missing from the list for
            # a few seconds afterwards. Look again before deciding it is gone.
            target = None
            for _ in range(3):
                time.sleep(0.01 if ctx.env.get("PRESENCE_FAST_POLL") else 3.0)
                try:
                    target = dev.select_device(ctx, serial)
                    break
                except HarnessError:
                    continue
        if target is not None:
            outcome["deploy"] = deploy_to(ctx, report, target, apk)
            return outcome
        try:
            target = dev.select_device(ctx, serial)
        except HarnessError as exc:
            report.step("deploy", exc.status, 0, str(exc), exc.hint)
            outcome["deploy"] = "waiting"
            return outcome
    outcome["deploy"] = deploy_to(ctx, report, target, apk)
    return outcome


def deploy_to(ctx: Context, report: Report, target: dict[str, Any], apk: dict[str, Any]) -> str:
    report.data["device"] = {"serial": target["serial"], "model": target["model"]}
    if not dev.install(ctx, report, target, apk):
        return "failed"
    return dev.launch_and_smoke(ctx, report, target, apk)


# ---- commands ----------------------------------------------------------------------------


def cmd_doctor(ctx: Context, args: argparse.Namespace) -> int:
    if args.unity_path:
        path = Path(args.unity_path)
        if not path.is_file():
            print(f"not a file: {path}")
            return 1
        ctx.save_local(unity_path=str(path))
    report = Report(ctx, "doctor")
    groups: dict[str, bool] = {"local build": True, "integration": True, "device": True}

    def check(group: str, name: str, ok: bool | None, detail: str, hint: str = "") -> None:
        status = "passed" if ok else ("partial" if ok is None else "blocked")
        if ok is False:
            groups[group] = False
        report.step(f"{group}: {name}", status, 0, detail, hint)

    version = ctx.config["unity_version"]
    editor = None
    try:
        editor = unity.find_editor(ctx)
        check("local build", "Unity editor", True, f"{version} via {editor['source']}")
    except HarnessError as exc:
        check("local build", "Unity editor", False, str(exc), exc.hint)
    if editor is not None:
        support = unity.android_support(editor["install"])
        missing = [name for name, present in support.items() if not present]
        check("local build", "Android Build Support", not missing,
              "player, SDK, NDK and OpenJDK present" if not missing else "missing: " + ", ".join(missing),
              "Unity Hub > Installs > the editor's gear > Add modules > Android Build Support (tick OpenJDK and SDK & NDK Tools)")
        licensed = unity.license_present(ctx.env)
        check("local build", "Unity licence", licensed,
              "a licence is active" if licensed else "no active licence" if licensed is False else "could not confirm a licence",
              "sign in and activate once: unity auth login, then unity license activate --personal --accept-eula")
    locked = unity.project_locked(ctx.project)
    check("local build", "project lock", True, "open in the Unity editor: builds will use a mirrored workspace" if locked else "not open in an editor")
    manifest = read_json(ctx.project / "Packages" / "manifest.json")
    check("local build", "package manifest", isinstance(manifest, dict) and "dependencies" in manifest,
          f"{len((manifest or {}).get('dependencies', {}))} dependencies pinned" if manifest else "Packages/manifest.json is missing or invalid")
    lock = (ctx.project / "Packages" / "packages-lock.json").is_file()
    check("local build", "package lock", True if lock else None, "packages-lock.json present" if lock else "no packages-lock.json yet",
          "the first editor run resolves packages and writes it; commit the file afterwards")
    need = ctx.config["min_free_disk_gb"]
    free = free_gb(ctx.repo)
    check("local build", "free disk", free >= need, f"{free:.0f} GB free on the repository drive (need {need})", "free some disk space")
    dotnet = run(tool_command(ctx, "PRESENCE_DOTNET_CMD", ["dotnet"]) + ["--version"], timeout=30, env=ctx.env)
    check("local build", ".NET SDK (core tests)", dotnet.code == 0, dotnet.output.strip().splitlines()[0] if dotnet.code == 0 else "not found",
          "winget install Microsoft.DotNet.SDK.8")

    link = read_json(Path(ctx.env.get("NAVIG_BRAIN_LINK_FILE") or Path.home() / ".navig-os" / "brain-link.json"))
    if isinstance(link, dict) and link.get("url"):
        check("integration", "NAVIG host link", True, f"this computer is linked to brain '{link.get('brainName') or '?'}'; pair the headset with: navig os link (run on the brain)")
    else:
        check("integration", "NAVIG host link", None, "no brain link on this computer (not needed to build)",
              "voice and live data need the headset paired to a NAVIG host: run `navig os link` on the host and enter the link in the headset")

    try:
        devices = dev.list_devices(ctx)
        try:
            target = dev.select_device(ctx, None, devices)
            check("device", "Quest headset", True, dev.describe(target))
        except HarnessError as exc:
            check("device", "Quest headset", False, str(exc), exc.hint)
    except HarnessError as exc:
        check("device", "adb", False, str(exc), exc.hint)

    print()
    for group, ok in groups.items():
        print(f"  {group:<12} {'ready' if ok else 'NOT READY'}")
    report.data["groups"] = groups
    # Only the local build decides the exit code: a missing headset or host never blocks an APK build.
    return report.finish("passed" if groups["local build"] else "blocked")


def cmd_test(ctx: Context, args: argparse.Namespace) -> int:
    report = Report(ctx, "test")
    ok = harness_tests(ctx, report) and contract_checks(ctx, report) and unity.run_core_tests(ctx, report)
    if ok and not args.portable:
        try:
            editor = unity.find_editor(ctx)
            unity.run_unity_tests(ctx, report, editor, unity.build_project(ctx, report))
        except HarnessError as exc:
            report.step("unity-tests", exc.status, 0, str(exc), exc.hint)
    return report.finish()


def cmd_verify(ctx: Context, args: argparse.Namespace) -> int:
    """Everything that needs no Unity licence, headset or credentials. Safe on any runner."""
    report = Report(ctx, "verify")
    harness_tests(ctx, report)
    contract_checks(ctx, report)
    unity.run_core_tests(ctx, report)
    return report.finish()


def cmd_build(ctx: Context, args: argparse.Namespace) -> int:
    report = Report(ctx, "build")
    pipeline(ctx, report, profile=args.profile, deploy=False, serial=None, force=args.force, unity_tests=not args.skip_unity_tests)
    return report.finish()


def cmd_devices(ctx: Context, args: argparse.Namespace) -> int:
    if args.forget:
        ctx.save_local(serial=None)
        print("forgot the remembered headset")
        return 0
    try:
        devices = dev.list_devices(ctx)
    except HarnessError as exc:
        print(f"{exc}\n  -> {exc.hint}")
        return 4
    remembered = ctx.local().get("serial")
    if not devices:
        print("no Android devices attached")
    for device in devices:
        print(("* " if device["serial"] == remembered else "  ") + dev.describe(device))
    if args.select:
        try:
            target = dev.select_device(ctx, args.select, devices)
        except HarnessError as exc:
            print(f"{exc}\n  -> {exc.hint}")
            return 4
        ctx.save_local(serial=target["serial"])
        print(f"remembered {target['serial']} for run, watch and smoke")
    elif remembered:
        print(f"remembered headset: {remembered}")
    else:
        print("no headset remembered; choose one with: navig unity devices --select <serial>")
    return 0


def remember(ctx: Context, serial: str | None) -> None:
    if serial and ctx.local().get("serial") != serial:
        ctx.save_local(serial=serial)   # an explicit --serial is a selection; it is not asked for again
        print(f"remembered headset {serial}")


def cmd_run(ctx: Context, args: argparse.Namespace) -> int:
    remember(ctx, args.serial)
    report = Report(ctx, "run")
    pipeline(ctx, report, profile=args.profile, deploy=True, serial=args.serial, force=args.force)
    return report.finish()


def cmd_smoke(ctx: Context, args: argparse.Namespace) -> int:
    remember(ctx, args.serial)
    report = Report(ctx, "smoke")
    apk = unity.last_good_apk(ctx, args.profile)
    if apk is None:
        report.step("smoke", "blocked", 0, "there is no verified APK yet", "build one first: navig unity build")
        return report.finish()
    report.data["apk"] = apk
    try:
        target = dev.select_device(ctx, args.serial)
    except HarnessError as exc:
        report.step("smoke", exc.status, 0, str(exc), exc.hint)
        return report.finish()
    report.data["device"] = {"serial": target["serial"], "model": target["model"]}
    dev.launch_and_smoke(ctx, report, target, apk)
    return report.finish()


_META_TAIL = "  externalObjects: {}\n  userData: \n  assetBundleName: \n  assetBundleVariant: \n"
_META_BODY = {
    ".cs": "MonoImporter:\n  externalObjects: {}\n  serializedVersion: 2\n  defaultReferences: []\n  executionOrder: 0\n"
           "  icon: {instanceID: 0}\n  userData: \n  assetBundleName: \n  assetBundleVariant: \n",
    ".asmdef": "AssemblyDefinitionImporter:\n" + _META_TAIL,
    ".shader": "ShaderImporter:\n  externalObjects: {}\n  defaultTextures: []\n  nonModifiableTextures: []\n"
               "  preprocessorOverride: 0\n  userData: \n  assetBundleName: \n  assetBundleVariant: \n",
    "package.json": "PackageManifestImporter:\n" + _META_TAIL,
    "folder": "folderAsset: yes\nDefaultImporter:\n" + _META_TAIL,
    "text": "TextScriptImporter:\n" + _META_TAIL,
}


def cmd_metas(ctx: Context, args: argparse.Namespace) -> int:
    """Creates the .meta file for any hand-written asset that lacks one. Existing metas are never
    rewritten (a GUID is an asset's identity). The GUID is derived from the path, so it is stable."""
    ignore = set(ctx.config["watch"]["ignore_dirs"])
    ignore_files = set(ctx.config["watch"]["ignore_files"])
    created = 0
    packages = ctx.project / "Packages"
    embedded = [p for p in sorted(packages.iterdir()) if p.is_dir()] if packages.is_dir() else []
    for root in (ctx.project / "Assets", *embedded):
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(ctx.project)
            if path.suffix == ".meta" or path.name.startswith(".") or path.name in ignore_files or any(part in ignore for part in rel.parts):
                continue
            meta = Path(str(path) + ".meta")
            if meta.exists():
                continue
            if path.is_dir():
                kind = "folder"
            elif path.name == "package.json":
                kind = "package.json"
            else:
                kind = path.suffix if path.suffix in _META_BODY else "text"
            guid = hashlib.md5(("navig-presence:" + rel.as_posix()).encode()).hexdigest()
            meta.write_text(f"fileFormatVersion: 2\nguid: {guid}\n{_META_BODY[kind]}", encoding="utf-8", newline="\n")
            created += 1
            print(f"  + {meta.relative_to(ctx.repo).as_posix()}")
    print(f"{created} meta file(s) created")
    return 0


def cmd_assets(ctx: Context, args: argparse.Namespace) -> int:
    """Downloads the pinned third-party art this project needs and git does not hold."""
    if args.resolve:
        count = assets.resolve(ctx)
        print(f"pinned {count} file(s) in {ctx.config['assets']['lock']}")
        return 0
    if args.check:
        absent = assets.missing(ctx, verify=args.verify)
        size = sum(entry["bytes"] for entry in absent)
        print("all pinned assets are present" if not absent else f"{len(absent)} file(s) missing or changed ({size / 1e6:.0f} MB): run navig unity assets")
        return 0 if not absent else 4
    report = Report(ctx, "assets")
    assets.fetch(ctx, report, verify=args.verify)
    return report.finish()


_PAIR_LINK = re.compile(r"https://[^\s'\"]+/os/[^\s'\"]+#link=[^\s'\"]+")


def cmd_pair(ctx: Context, args: argparse.Namespace) -> int:
    """Hands a single-use pairing link to the headset over USB, so it is never typed in VR.
    The link comes from `navig os link` on the host. It is not printed, logged or stored here."""
    import getpass
    remember(ctx, args.serial)
    link = (args.link or getpass.getpass("pairing link (input hidden): ")).strip()
    if not _PAIR_LINK.fullmatch(link):
        print("that is not a NAVIG pairing link (https://<relay>/os/<id>#link=<code>...)")
        return 1
    report = Report(ctx, "pair")
    try:
        target = dev.select_device(ctx, args.serial)
        activity = dev.resolve_activity(ctx, target["serial"])
    except HarnessError as exc:
        report.step("pair", exc.status, 0, str(exc), exc.hint)
        return report.finish()
    package = ctx.config["application_id"]
    dev.adb_run(ctx, target["serial"], "shell", "am", "force-stop", package)
    # Quoted for the device shell: the link contains '#' and '&'.
    res = dev.adb_run(ctx, target["serial"], "shell", "am", "start", "-n", activity, "--es", "presence_pair", "'" + link + "'")
    ok = res.code == 0 and "Error" not in res.output
    report.step("pair", "passed" if ok else "failed", res.seconds,
                "link delivered; the headset shows 'Paired with <host>' when it is accepted" if ok else "the app could not be started")
    return report.finish()


def cmd_diagnose(ctx: Context, args: argparse.Namespace) -> int:
    latest = read_json(ctx.report_dir / "latest.json")
    if not isinstance(latest, dict):
        print("no run recorded yet")
        return 1
    print(f"{latest['command']}  {latest['status'].upper()}  started {latest['started']}  run {latest['run_id']}")
    for step in latest["steps"]:
        print(f"  {step['status']:<8} {step['name']:<28} {step['seconds']:>7.1f}s  {step['detail'][:110]}")
    failure = latest.get("first_failure")
    if not failure:
        print("no failure in the last run")
        return 0
    print(f"\nfirst actionable failure: {failure['step']} ({failure['status']})\n  {failure['message']}")
    if failure.get("hint"):
        print(f"  -> {failure['hint']}")
    if failure.get("log") and Path(failure["log"]).is_file():
        lines = Path(failure["log"]).read_text(encoding="utf-8", errors="replace").splitlines()
        interesting = [i for i, line in enumerate(lines) if re.search(r"error CS\d+|Exception|FATAL|BUILD FAILED|\bError\b", line)]
        start = max(0, (interesting[0] if interesting else len(lines)) - 3)
        print(f"\n  {failure['log']} (from line {start + 1}):")
        for line in lines[start:start + 25]:
            print("    " + line[:220])
    return 1


def cmd_watch(ctx: Context, args: argparse.Namespace, *, sleep: Callable[[float], None] = time.sleep,
              clock: Callable[[], float] = time.monotonic, max_cycles: int | None = None) -> int:
    """The development loop: build once, then rebuild (and redeploy) whenever an input changes."""
    remember(ctx, args.serial)
    deploy = not args.build_only
    watch = ctx.config["watch"]
    roots = watch["apk_inputs"] + watch["host_inputs"]
    queue = ChangeQueue(float(watch["debounce_s"]))
    known = scan(ctx, roots)
    waiting_apk: dict[str, Any] | None = None    # verified APK not yet on the headset
    waiting_serial: str | None = None
    queue.on_change("apk", clock() - queue.debounce_s)   # the initial build
    force = args.force
    cycles = 0
    print(f"watching {len(known)} files; deploy {'on' if deploy else 'off (--build-only)'}; Ctrl+C to stop", flush=True)
    try:
        while max_cycles is None or cycles < max_cycles:
            cycles += 1
            current = scan(ctx, roots)
            paths = changed_paths(known, current)
            if paths:
                known = current
                kind = classify(ctx, paths)
                queue.on_change(kind, clock())
                print(f"changed: {paths[0]}" + (f" (+{len(paths) - 1} more)" if len(paths) > 1 else "") + f" -> {kind}", flush=True)
            job = queue.next_job(clock())
            if job == "host":
                report = Report(ctx, "watch:host")   # harness or test-only edit: no APK rebuild
                harness_tests(ctx, report) and contract_checks(ctx, report) and unity.run_core_tests(ctx, report)
                report.finish()
                queue.job_finished()
            elif job == "apk":
                report = Report(ctx, "watch")
                outcome = pipeline(ctx, report, profile=args.profile, deploy=deploy, serial=args.serial, force=force)
                force = False
                if outcome["deploy"] == "waiting" and outcome["apk"]:
                    waiting_apk, waiting_serial = outcome["apk"], args.serial or ctx.local().get("serial")
                    print(f"keeping verified build {waiting_apk['build_id']} for {waiting_serial} until it reconnects", flush=True)
                elif outcome["apk"]:
                    waiting_apk = None
                report.finish()
                queue.job_finished()
            elif waiting_apk and deploy and not queue.pending:
                # Resume only on the very same authorised headset, with the newest verified APK.
                try:
                    devices = dev.list_devices(ctx)
                except HarnessError:
                    devices = []
                if any(d["serial"] == waiting_serial and d["state"] == "device" for d in devices):
                    report = Report(ctx, "watch:deploy")
                    try:
                        deploy_to(ctx, report, dev.select_device(ctx, waiting_serial, devices), waiting_apk)
                        waiting_apk = None
                    except HarnessError as exc:
                        report.step("deploy", exc.status, 0, str(exc), exc.hint)
                    report.finish()
            sleep(0.5)
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


def main(argv: list[str] | None = None, ctx: Context | None = None) -> int:
    parser = argparse.ArgumentParser(prog="navig unity", description="Build, deploy and verify a Unity Android/Quest project.")
    parser.add_argument("--config", help="project config file, or a folder to search from")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser, *, serial: bool = False, build: bool = False) -> None:
        p.add_argument("--profile", default="dev")
        if serial:
            p.add_argument("--serial", help="the Quest to deploy to (remembered afterwards)")
        if build:
            p.add_argument("--force", action="store_true", help="rebuild even if no input changed")

    p = sub.add_parser("doctor", help="check what this machine can do: build, integrate, deploy")
    p.add_argument("--unity-path", help="remember an explicit Unity editor executable")
    p = sub.add_parser("test", help="harness tests, contract checks, core tests and Unity EditMode tests")
    p.add_argument("--portable", action="store_true", help="skip the tests that need a Unity editor")
    p = sub.add_parser("build", help="test and build the APK")
    common(p, build=True)
    p.add_argument("--skip-unity-tests", action="store_true")
    p = sub.add_parser("devices", help="list attached devices and choose the headset")
    p.add_argument("--select", metavar="SERIAL")
    p.add_argument("--forget", action="store_true")
    common(sub.add_parser("run", help="test, build, install, launch and smoke-test"), serial=True, build=True)
    p = sub.add_parser("watch", help="rebuild and redeploy on every change (the normal loop)")
    common(p, serial=True, build=True)
    p.add_argument("--build-only", action="store_true", help="never touch a device")
    common(sub.add_parser("smoke", help="launch the last verified APK and check its startup milestones"), serial=True)
    p = sub.add_parser("diagnose", help="explain the last run")
    p.add_argument("--last", action="store_true", help="(default) the most recent run")
    sub.add_parser("metas", help="create missing Unity .meta files for hand-written assets")
    p = sub.add_parser("assets", help="download the pinned third-party art that is too large for git")
    p.add_argument("--resolve", action="store_true", help="rewrite the lock from the want list (asks the source for exact files)")
    p.add_argument("--check", action="store_true", help="only say what is missing; download nothing")
    p.add_argument("--verify", action="store_true", help="re-hash files that are already present")
    p = sub.add_parser("pair", help="send a `navig os link` pairing link to the headset over USB")
    common(p, serial=True)
    p.add_argument("--link", help="omit to be prompted without echo")
    p = sub.add_parser("verify", help="portable checks only")
    p.add_argument("--ci", action="store_true", help="(default) no Unity, device or credentials needed")

    args = parser.parse_args(argv)
    try:
        ctx = ctx or load_context(args.config)
        handler = {"doctor": cmd_doctor, "test": cmd_test, "build": cmd_build, "devices": cmd_devices, "run": cmd_run,
                   "watch": cmd_watch, "smoke": cmd_smoke, "diagnose": cmd_diagnose, "verify": cmd_verify,
                   "metas": cmd_metas, "pair": cmd_pair, "assets": cmd_assets}[args.command]
        return handler(ctx, args)
    except HarnessError as exc:
        print(f"error: {exc}" + (f"\n  -> {exc.hint}" if exc.hint else ""))
        return 1


