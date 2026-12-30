"""Shared plumbing for the Unity build harness: config discovery, paths, processes, run reports."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_NAMES = ("navig-unity.json", "presence.config.json")


class HarnessError(Exception):
    """A failure the operator can act on. `hint` says what to do next."""

    def __init__(self, message: str, hint: str = "", status: str = "failed"):
        super().__init__(message)
        self.hint = hint
        self.status = status


@dataclass
class Context:
    repo: Path
    config: dict[str, Any]
    state_dir: Path          # .dev/presence  (local, never committed)
    report_dir: Path         # .dev/reports/presence
    env: dict[str, str] = field(default_factory=lambda: dict(os.environ))

    @property
    def project(self) -> Path:
        return self.repo / self.config["project_path"]

    @property
    def local_file(self) -> Path:
        return self.state_dir / "local.json"

    def local(self) -> dict[str, Any]:
        return read_json(self.local_file) or {}

    def save_local(self, **changes: Any) -> None:
        data = self.local()
        data.update(changes)
        write_json(self.local_file, data)

    def profile(self, name: str) -> dict[str, Any]:
        profiles = self.config["profiles"]
        if name not in profiles:
            raise HarnessError(f"unknown profile '{name}'", f"available: {', '.join(profiles)}")
        return profiles[name]

    def timeout(self, key: str) -> int:
        return int(self.config["timeouts_s"][key])


def env_get(env: dict[str, str], name: str) -> str | None:
    """Reads a variable the way the platform does. Windows names are case-insensitive, and a
    plain copy of os.environ holds them upper-cased, so env.get("ProgramFiles") finds nothing."""
    if name in env:
        return env[name]
    if os.name == "nt":
        upper = name.upper()
        for key, value in env.items():
            if key.upper() == upper:
                return value
    return None


def invocation_dir(env: dict[str, str]) -> Path:
    """Where the operator ran the command. navig changes into the active space before a command
    runs and records the real directory in NAVIG_INVOCATION_CWD, so the process cwd is not it."""
    raw = env.get("NAVIG_INVOCATION_CWD")
    if raw and Path(raw).is_dir():
        return Path(raw)
    return Path.cwd()


def find_config(start: Path) -> Path | None:
    """The nearest project config: in this folder or a parent, or one level down in apps/<name>/."""
    start = start.resolve()
    for folder in (start, *start.parents):
        for name in CONFIG_NAMES:
            if (folder / name).is_file():
                return folder / name
        apps = folder / "apps"
        if apps.is_dir():
            found = sorted(p for name in CONFIG_NAMES for p in apps.glob(f"*/{name}"))
            if found:
                return found[0]
    return None


def load_context(config: Path | str | None = None, env: dict[str, str] | None = None) -> Context:
    """Loads a project config. `config` is the file, or a folder to search from; without it the
    search starts where the operator is standing. NAVIG_UNITY_CONFIG names the file directly."""
    env = dict(env if env is not None else os.environ)
    given = config or env.get("NAVIG_UNITY_CONFIG")
    if given:
        path = Path(given).expanduser()
        if not path.is_absolute():
            path = invocation_dir(env) / path
        config_path = path if path.is_file() else find_config(path)
    else:
        config_path = find_config(invocation_dir(env))
    if config_path is None:
        raise HarnessError("no Unity project config found here",
                           "run this inside a repository that has a navig-unity.json (or presence.config.json), or pass --config <file>")
    data = read_json(config_path)
    if not isinstance(data, dict) or "project_path" not in data:
        raise HarnessError(f"missing or unreadable {config_path}")
    repo = (config_path.parent / data.get("root", ".")).resolve()
    dev = Path(env.get("PRESENCE_DEV_DIR") or repo / ".dev")
    name = str(data.get("name", "presence"))
    return Context(repo=repo, config=data, state_dir=dev / name, report_dir=dev / "reports" / name, env=env)


def read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---- processes ---------------------------------------------------------------------------


@dataclass
class ProcResult:
    code: int | None         # None: the process was killed at the timeout
    output: str
    seconds: float

    @property
    def timed_out(self) -> bool:
        return self.code is None


def tool_command(ctx: Context, env_key: str, default: list[str] | None) -> list[str] | None:
    """A tool is an argv prefix. PRESENCE_<TOOL>_CMD overrides it (a JSON list or a shell-style
    string), which is how the tests substitute fake Unity and adb processes."""
    override = ctx.env.get(env_key)
    if override:
        override = override.strip()
        if override.startswith("["):
            return [str(part) for part in json.loads(override)]
        return shlex.split(override, posix=os.name != "nt")
    return default


def run(argv: list[str], *, timeout: float, cwd: Path | None = None, env: dict[str, str] | None = None,
        log: Path | None = None) -> ProcResult:
    """Runs a process to completion with a hard timeout that kills the whole tree."""
    started = time.monotonic()
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(
            argv, cwd=str(cwd) if cwd else None, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, creationflags=flags, start_new_session=os.name != "nt")
    except OSError as exc:
        return ProcResult(127, f"could not start {argv[0]}: {exc}", 0.0)
    try:
        raw, _ = proc.communicate(timeout=timeout)
        code: int | None = proc.returncode
    except subprocess.TimeoutExpired:
        kill_tree(proc.pid)
        try:
            raw, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            raw = b""
        code = None
    text = raw.decode("utf-8", errors="replace")
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(redact(text), encoding="utf-8")
    return ProcResult(code, text, time.monotonic() - started)


def kill_tree(pid: int) -> None:
    """Kills one process tree that this harness started. Never matches by name."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
    else:
        import signal
        # These exist on POSIX only; looked up by name so the module also type-checks on Windows.
        killpg = getattr(os, "killpg", None)
        getpgid = getattr(os, "getpgid", None)
        sigkill = getattr(signal, "SIGKILL", None)
        if killpg is None or getpgid is None or sigkill is None:
            return
        try:
            killpg(getpgid(pid), sigkill)
        except (ProcessLookupError, PermissionError):
            pass


# ---- redaction ---------------------------------------------------------------------------

_REDACTIONS = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[redacted]"),
    (re.compile(r'(?i)("(?:device_?token|token|api_?key|authorization|code|audio_b64|image_b64)"\s*:\s*")[^"]*(")'), r"\1[redacted]\2"),
    (re.compile(r"(#link=)[^&\s\"]+"), r"\1[redacted]"),
    (re.compile(r"\b[A-Fa-f0-9]{32,}\b"), "[redacted]"),
    (re.compile(r"\b[A-Za-z0-9+/_-]{48,}={0,2}"), "[redacted]"),
]


def redact(text: str) -> str:
    """Mirrors Navig.Presence.Core.Redactor: no tokens, pairing codes or media payloads in any log."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


# ---- run reports -------------------------------------------------------------------------


class Report:
    """One harness run. Written to runs/<id>/report.json and mirrored to latest.json."""

    def __init__(self, ctx: Context, command: str):
        self.ctx = ctx
        self.run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
        self.dir = ctx.report_dir / "runs" / self.run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.data: dict[str, Any] = {
            "run_id": self.run_id, "command": command, "started": _now(), "status": "running",
            "steps": [], "first_failure": None, "apk": None, "device": None, "timings_s": {},
        }
        self._clock = time.monotonic()

    def log_path(self, name: str) -> Path:
        return self.dir / name

    def step(self, name: str, status: str, seconds: float = 0.0, detail: str = "", hint: str = "", log: Path | None = None) -> None:
        entry = {"name": name, "status": status, "seconds": round(seconds, 2), "detail": redact(detail)}
        if hint:
            entry["hint"] = hint
        if log is not None:
            entry["log"] = str(log)
        self.data["steps"].append(entry)
        self.data["timings_s"][name] = round(seconds, 2)
        if status in ("failed", "blocked") and self.data["first_failure"] is None:
            self.data["first_failure"] = {"step": name, "status": status, "message": redact(detail), "hint": hint,
                                          "log": str(log) if log else None}
        mark = {"passed": "ok ", "failed": "FAIL", "blocked": "BLOCKED", "partial": "PARTIAL", "skipped": "skip"}.get(status, status)
        line = f"  [{mark}] {name}"
        if seconds >= 0.05:
            line += f" ({seconds:.1f}s)"
        if detail:
            line += f" - {redact(detail).splitlines()[0][:200]}"
        print(line, flush=True)
        if hint and status in ("failed", "blocked", "partial"):
            print(f"         -> {hint}", flush=True)

    def finish(self, status: str | None = None) -> int:
        statuses = [s["status"] for s in self.data["steps"]]
        if status is None:
            if "failed" in statuses:
                status = "failed"
            elif "blocked" in statuses:
                status = "blocked"
            elif "partial" in statuses:
                status = "partial"
            else:
                status = "passed"
        self.data["status"] = status
        self.data["finished"] = _now()
        self.data["timings_s"]["total"] = round(time.monotonic() - self._clock, 2)
        write_json(self.dir / "report.json", self.data)
        write_json(self.ctx.report_dir / "latest.json", self.data)
        print(f"{self.data['command']}: {status.upper()}  (report: {self.ctx.report_dir / 'latest.json'})", flush=True)
        return {"passed": 0, "partial": 3, "blocked": 4}.get(status, 1)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def free_gb(path: Path) -> float:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free / (1 << 30)
