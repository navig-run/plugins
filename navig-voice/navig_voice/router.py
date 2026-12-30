"""The seam to the core NAVIG Reflex: JSON over the ``navig ask`` CLI, never an import.

``navig-voice`` is a **standalone** plugin (it runs with only ``navig-sdk``
installed), so it cannot import the core router. The contract is the core CLI's
Answer envelope (``core/navig/ui/answer.py`` / ``answer.schema.json``), reached
with a fixed argv list and parsed as JSON:

* ``navig ask "<text>" --plan --profile fast --json``
  — pure: the tool, resolved target, blast radius and a ``commit_token``;
* ``navig ask "<text>" --plan --execute --profile fast --json``
  — the deterministic executor for a *read-only* tool (never the LLM);
* ``navig ask "<text>" --commit <token> --json``
  — effectful, exactly once; a replay returns the stored Answer. The question is
  still a required positional, so the original utterance is passed (and
  :data:`CONFIRM_QUESTION` on the second-process ``--confirm`` path); a token-only
  commit would fail on a CLI that has not relaxed the argument yet.
* ``navig ask "<text>" --profile fast --json``
  — profile-driven execution (kept for callers that already know a tool matched).

A missing — or pre-Reflex — core CLI is not an error: :meth:`RouterClient.available`
returns ``False``, every call returns ``None``, and the engine keeps its local
NLU/skills path untouched, so a turn never dead-ends. The engine only calls
:meth:`execute`/`commit` **after** a plan named a tool, so an unmatched utterance
can never fall through to the core LLM path.

Nothing here builds a shell string: the argv is a list and the user's words are a
single element. Tests inject a runner and never spawn a process.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Sequence

try:  # NAVIG's canonical windowless-spawn helper; this plugin also runs standalone
    from navig.platform.process import spawn_kwargs
except ImportError:  # pragma: no cover - standalone without navig core

    def spawn_kwargs(**_kwargs: object) -> dict[str, object]:
        return {}


_log = logging.getLogger(__name__)

Runner = Callable[[list[str], float], "CommandResult"]

DEFAULT_PROFILE = "fast"
PROFILES = ("safe", "fast", "campaign")
DEFAULT_TIMEOUT = 10.0

#: Options a core CLI must advertise before this client trusts it. A pre-Reflex
#: `navig ask` owns `--plan` but neither `--commit` nor `--json`; integrating
#: against it would error on every turn, so `available()` refuses it instead.
_REQUIRED_HELP_OPTIONS = ("--commit", "--json")

#: The question sent when a commit's original utterance is unknown (a `--confirm
#: <token>` typed in a second process). `navig ask` still takes QUESTION as a
#: positional argument, so a raw `--commit` token-only call would fail on a CLI
#: that has not yet relaxed it; core ignores QUESTION when `--commit` is given.
CONFIRM_QUESTION = "confirm"


@dataclass
class CommandResult:
    """Outcome of one subprocess call."""

    ok: bool
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
    missing: bool = False
    timed_out: bool = False


def run_cli(argv: Sequence[str], timeout: float = DEFAULT_TIMEOUT) -> CommandResult:
    """Run one argv list (never through a shell) and capture UTF-8 text."""
    command = [str(item) for item in argv]
    try:
        process = subprocess.run(  # noqa: S603 - fixed argv list, no shell
            command,
            capture_output=True,
            timeout=timeout,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            **spawn_kwargs(),
        )
    except FileNotFoundError:
        return CommandResult(ok=False, returncode=127, missing=True)
    except subprocess.TimeoutExpired:
        return CommandResult(ok=False, returncode=124, timed_out=True)
    except OSError as exc:  # pragma: no cover - defensive
        return CommandResult(ok=False, returncode=126, stderr=str(exc))
    return CommandResult(
        ok=process.returncode == 0,
        stdout=process.stdout or "",
        stderr=process.stderr or "",
        returncode=process.returncode,
    )


def json_payload(result: CommandResult) -> Any:
    """Parse a command's ``--json`` output, tolerating a banner line before it."""
    text = (result.stdout or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith(("{", "[")):
                try:
                    return json.loads(line)
                except ValueError:
                    continue
    return None


def failure_text(result: CommandResult, command: str = "navig ask") -> str:
    """A short, honest reason — never a traceback, never a secret."""
    if result.missing:
        return f"{command} is not installed"
    if result.timed_out:
        return f"{command} timed out"
    payload = json_payload(result)
    if isinstance(payload, dict):
        parts = [
            str(payload[key]).strip()
            for key in ("error", "detail", "hint", "message")
            if isinstance(payload.get(key), str) and str(payload[key]).strip()
        ]
        if parts:
            return " — ".join(parts)[:300]
    text = (result.stderr or "").strip() or (result.stdout or "").strip()
    if text:
        first = " ".join(text.splitlines()[-2:])[:300]
        return first or f"{command} exited with status {result.returncode}"
    return f"{command} exited with status {result.returncode}"


def answer_from_payload(payload: Any) -> dict[str, Any] | None:
    """The Answer mapping inside a ``navig ask --json`` payload, or ``None``.

    Accepts the documented top-level envelope, a ``{"answer": {...}}`` wrapper,
    and the pre-Reflex shape where an old ``--plan`` wrote prose to stdout (which
    yields no JSON and therefore ``None`` — the caller falls back).
    """
    if not isinstance(payload, dict):
        return None
    answer: Any = payload.get("answer")
    if not isinstance(answer, dict):
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("answer"), dict):
            answer = data["answer"]
    if isinstance(answer, dict):
        payload = answer
    # A bare error envelope (``{"ok": false, "error": ...}``) is not an Answer: it
    # must carry at least one content channel. This keeps a core refusal on the
    # fallback path instead of rendering an empty reply.
    if not any(
        key in payload for key in ("speech", "display_text", "plan", "directives")
    ):
        return None
    return dict(payload)


def plan_from_answer(answer: Any) -> dict[str, Any] | None:
    """The plan metadata of an Answer (``answer["plan"]`` or ``data["plan"]``)."""
    if not isinstance(answer, dict):
        return None
    plan = answer.get("plan")
    if isinstance(plan, dict):
        return plan
    data = answer.get("data")
    if isinstance(data, dict) and isinstance(data.get("plan"), dict):
        return data["plan"]
    return None


class RouterClient:
    """The core NAVIG Reflex, reached through the ``navig ask`` JSON contract."""

    def __init__(
        self,
        *,
        navig_bin: str = "navig",
        profile: str = DEFAULT_PROFILE,
        runner: Runner | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self._runner: Runner = runner or run_cli
        wanted = str(profile or "").strip().lower()
        self.profile = wanted if wanted in PROFILES else DEFAULT_PROFILE
        self.timeout = float(timeout)
        self.navig = shutil.which(navig_bin) or str(navig_bin)
        self._available: bool | None = None
        #: Why the last call declined (empty when it succeeded) — actionable text
        #: for a surface that wants to explain a failed confirmation.
        self.last_error = ""

    # ── availability ─────────────────────────────────────────────────────

    @property
    def known_available(self) -> bool | None:
        """The cached availability (``None`` = not probed yet), for diagnostics."""
        return self._available

    def available(self) -> bool:
        """Is the core NAVIG Reflex CLI present? Cached — a turn must stay fast."""
        if self._available is not None:
            return self._available
        result = self._runner([self.navig, "ask", "--help"], min(5.0, self.timeout))
        found = bool(result.ok) and not result.missing
        if found:
            text = (result.stdout or "") + (result.stderr or "")
            # An old `navig ask` has --plan but neither --commit nor --json. Refuse
            # it so the engine falls back instead of erroring on every turn.
            if text.strip() and any(option not in text for option in _REQUIRED_HELP_OPTIONS):
                found = False
        self._available = found
        return found

    def unavailable(self) -> str:
        """A one-line, actionable reason — empty when the router is available."""
        if self.available():
            return ""
        return (
            "the core NAVIG Reflex is unavailable (`navig ask --commit --json`) — "
            "using the local NLU/skills path"
        )

    # ── calls ────────────────────────────────────────────────────────────

    def plan(self, text: str) -> dict[str, Any] | None:
        """Plan only (pure): returns the Answer carrying a ``commit_token``."""
        return self._request(["ask", text, "--plan", "--profile", self.profile])

    def execute(self, text: str) -> dict[str, Any] | None:
        """Execute a matched **read-only** tool deterministically (no LLM path)."""
        return self._request(
            ["ask", text, "--plan", "--execute", "--profile", self.profile]
        )

    def ask(self, text: str) -> dict[str, Any] | None:
        """Profile-driven execution (only after a plan named a tool)."""
        return self._request(["ask", text, "--profile", self.profile])

    def commit(self, token: str, text: str = "") -> dict[str, Any] | None:
        """Execute one plan exactly once; a replay returns the stored Answer.

        The documented shape is ``navig ask "<text>" --commit <token> --json`` —
        the question stays a required positional, so the original utterance is
        passed when known (and :data:`CONFIRM_QUESTION` on the second-process
        ``--confirm`` path). Core ignores it when ``--commit`` is given.
        """
        wanted = str(token or "").strip()
        if not wanted:
            self.last_error = "a commit needs the token printed by --plan"
            return None
        question = str(text or "").strip() or CONFIRM_QUESTION
        return self._request(["ask", question, "--commit", wanted])

    # ── plumbing ─────────────────────────────────────────────────────────

    def _request(self, argv: list[str]) -> dict[str, Any] | None:
        """Run ``navig <argv> --json`` and return its Answer, or ``None``."""
        self.last_error = ""
        if not self.available():
            self.last_error = self.unavailable()
            return None
        command = [self.navig, *argv, "--json"]
        result = self._runner(command, self.timeout)
        payload = json_payload(result)
        answer = answer_from_payload(payload)
        if answer is None:
            if not result.ok:
                self.last_error = failure_text(result, "navig ask")
            elif payload is not None and isinstance(payload, dict):
                # A JSON object that is not an Answer: an old/pre-Reflex core.
                self.last_error = "the core CLI did not return an Answer envelope"
            return None
        return answer


__all__ = [
    "CommandResult",
    "DEFAULT_PROFILE",
    "DEFAULT_TIMEOUT",
    "PROFILES",
    "RouterClient",
    "answer_from_payload",
    "failure_text",
    "json_payload",
    "plan_from_answer",
    "run_cli",
]
