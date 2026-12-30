"""Deploy the NAVIG mailroom Worker into the operator's *own* Cloudflare account.

The Worker that ships with this plugin is a template, not a deployment: `navig mailroom
init` copies it into a directory the operator owns, `deploy` uploads it, and `rules` points
a domain's aliases at it. Nothing here names a NAVIG account, a database or a worker id —
a second person runs the same three commands against their own account.

Auth belongs to wrangler, on purpose: the CLI already knows how to use either a logged-in
OAuth session or an API token exported in the operator's own shell, and it refreshes what
it owns. This module never reads, holds or forwards a credential — it only runs the
commands and reports what they said.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

TEMPLATE_DIR = Path(__file__).resolve().parent / "mailroom_worker"
PLACEHOLDER = re.compile(r"__([A-Z_]+)__")
TIMEOUT = 30.0


class MailroomEdgeError(RuntimeError):
    """A deploy step failed with a message worth showing the operator as-is."""


# ── template → a directory the operator owns ──────────────────────────────


@dataclass(frozen=True)
class TemplateVars:
    worker_name: str = "navig-mailroom"
    domain: str = ""
    forward_to: str = ""
    default_from: str = ""
    default_from_name: str = "NAVIG mailroom"
    notify_aliases: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "WORKER_NAME": self.worker_name,
            "DOMAIN": self.domain,
            "FORWARD_TO": self.forward_to,
            "DEFAULT_FROM": self.default_from,
            "DEFAULT_FROM_NAME": self.default_from_name,
            "NOTIFY_ALIASES": self.notify_aliases,
        }


def template_files() -> list[Path]:
    """Every file in the shipped template."""
    return sorted(p for p in TEMPLATE_DIR.rglob("*") if p.is_file())


def render(text: str, values: dict[str, str]) -> str:
    """Substitute ``__NAME__`` placeholders; an unknown placeholder is left alone."""

    def replace(match: re.Match[str]) -> str:
        return values.get(match.group(1), match.group(0))

    return PLACEHOLDER.sub(replace, text)


def scaffold(target: Path, values: TemplateVars, *, force: bool = False) -> list[str]:
    """Copy the template into *target* and fill its placeholders.

    Returns the written paths (relative, POSIX). Refuses a non-empty directory unless
    *force*: merging into somebody's existing Worker project is how a deploy overwrites
    work that was not ours.
    """
    if target.exists() and any(target.iterdir()) and not force:
        raise MailroomEdgeError(
            f"{target} is not empty — pick a new directory or pass --force to overwrite the template files"
        )
    payload = values.as_dict()
    written: list[str] = []
    for source in template_files():
        relative = source.relative_to(TEMPLATE_DIR)
        name = relative.as_posix()
        if name.endswith(".tmpl"):
            name = name[: -len(".tmpl")]
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.suffix in {".json", ".jsonc", ".js", ".md", ".tmpl"}:
            destination.write_text(render(source.read_text(encoding="utf-8"), payload), encoding="utf-8")
        else:
            shutil.copy2(source, destination)
        written.append(name)
    return written


# ── wrangler as the only auth surface ─────────────────────────────────────


def has_config(directory: Path) -> bool:
    return (directory / "wrangler.jsonc").exists() or (directory / "wrangler.toml").exists()


def _run(argv: list[str], *, cwd: Path, timeout: int = 600) -> tuple[int, str]:
    """Run a command with the operator's own environment; never with a credential of ours."""
    completed = subprocess.run(  # noqa: S603 — fixed argv, no shell
        argv,
        cwd=cwd,
        capture_output=True,
        timeout=timeout,
        check=False,
        shell=False,
    )
    from navig.core.proc_text import decode_console_output

    return int(completed.returncode), decode_console_output(completed.stdout + completed.stderr)


def _npx() -> str:
    return shutil.which("npx") or "npx"


@dataclass
class DeployResult:
    returncode: int = 0
    output: str = ""
    installed: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def install(directory: Path) -> tuple[int, str]:
    """``npm install`` once — a Worker bundle needs postal-mime before wrangler runs."""
    if (directory / "node_modules" / "postal-mime").exists():
        return 0, "dependencies already installed"
    npm = shutil.which("npm") or "npm"
    return _run([npm, "install", "--no-audit", "--no-fund"], cwd=directory, timeout=900)


def deploy(directory: Path, *, dry_run: bool = False) -> DeployResult:
    """Install what the Worker needs, then deploy it with ``wrangler deploy``."""
    if not has_config(directory):
        raise MailroomEdgeError(
            f"{directory} holds no wrangler.jsonc — run `navig mailroom init {directory}` first"
        )
    result = DeployResult()
    code, install_output = install(directory)
    result.installed = code == 0
    if code != 0:
        result.returncode = code
        result.output = install_output
        result.notes.append("npm install failed — the Worker cannot bundle without its dependencies")
        return result
    argv = [_npx(), "wrangler", "deploy"]
    if dry_run:
        argv.append("--dry-run")
    result.returncode, result.output = _run(argv, cwd=directory)
    return result


def put_secrets(directory: Path, values: dict[str, str]) -> tuple[int, str]:
    """Upload secrets in one ``wrangler secret bulk`` call, via a private temp file."""
    import os
    import tempfile

    if not values:
        return 0, "no secrets to upload"
    fd, name = tempfile.mkstemp(prefix="navig-mailroom-put-", suffix=".json")
    path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(values, handle)
        return _run([_npx(), "wrangler", "secret", "bulk", str(path)], cwd=directory, timeout=300)
    finally:
        try:
            path.unlink()
        except OSError:  # pragma: no cover — best effort; values are already uploaded
            pass


# ── email routing rules ───────────────────────────────────────────────────


def catch_all_argv(zone: str, *, destination: str = "", action: str = "forward") -> list[str]:
    """The wrangler argv that points a zone's catch-all at a mailbox (or drops it).

    wrangler's catch-all command accepts only ``forward`` and ``drop``: a Worker action on
    the catch-all exists in the Cloudflare API alone, so per-address Worker routing is what
    :func:`rule_argv` does, and a whole-zone Worker belongs in the dashboard.
    """
    if action not in {"forward", "drop"}:
        raise MailroomEdgeError("catch-all accepts forward or drop; route a Worker per address instead")
    argv = [
        _npx(),
        "wrangler",
        "email",
        "routing",
        "rules",
        "update",
        zone,
        "catch-all",
        "--enabled",
        "true",
        "--name",
        "Catch-all to the mailroom",
        "--action-type",
        action,
    ]
    if action == "forward":
        if not destination:
            raise MailroomEdgeError("a forward catch-all needs a verified destination address")
        argv += ["--action-value", destination]
    return argv


def rule_argv(zone: str, address: str, *, worker: str = "", destination: str = "") -> list[str]:
    """The wrangler argv that routes ONE address to a Worker, or to a mailbox."""
    if bool(worker) == bool(destination):
        raise MailroomEdgeError("pass exactly one of destination=<address> or worker=<script name>")
    argv = [
        _npx(),
        "wrangler",
        "email",
        "routing",
        "rules",
        "create",
        zone,
        "--match-type",
        "literal",
        "--match-field",
        "to",
        "--match-value",
        address,
        "--name",
        f"mailroom to {worker or destination}",
    ]
    if worker:
        argv += ["--action-type", "worker", "--action-value", worker]
    else:
        argv += ["--action-type", "forward", "--action-value", destination]
    return argv


def catch_all(zone: str, *, destination: str = "", action: str = "forward") -> tuple[int, str]:
    """Run :func:`catch_all_argv` from the current directory."""
    return _run(catch_all_argv(zone, destination=destination, action=action), cwd=Path.cwd(), timeout=300)


def create_rule(zone: str, address: str, *, worker: str = "", destination: str = "") -> tuple[int, str]:
    """Run :func:`rule_argv` from the current directory."""
    return _run(rule_argv(zone, address, worker=worker, destination=destination), cwd=Path.cwd(), timeout=300)


# ── health ────────────────────────────────────────────────────────────────


def health(url: str) -> dict[str, object]:
    """GET ``/health`` from a deployed Worker; returns its JSON, never a token."""
    target = url.rstrip("/") + "/health"
    try:
        request = urllib.request.Request(
            target,
            # workers.dev answers 403 to a bare python-urllib agent, and a health check is
            # the one call that must work from a script.
            headers={"User-Agent": "navig-mailroom-health/1.0 (+https://navig.run)"},
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return json.loads(response.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        raise MailroomEdgeError(f"{target} answered HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise MailroomEdgeError(f"{target} unreachable: {exc.reason}") from exc


def health_rows(info: dict[str, object]) -> list[tuple[str, str]]:
    """The /health payload as (label, value) rows for a Rich table."""
    return [
        ("worker", str(info.get("worker") or "—")),
        ("domain", str(info.get("domain") or "—")),
        ("forwarding", "yes" if info.get("forwarding") else "no"),
        ("records", "yes" if info.get("records") else "no (no EVENTS namespace)"),
        ("notify aliases", ", ".join(str(a) for a in (info.get("notify_aliases") or [])) or "—"),
    ]
