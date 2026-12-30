"""The delegation engine — one code path behind the CLI and the MCP tools.

Everything a delegation needs happens here, in this order, and the order is the design:

1. **Route** — turn the request into a task, a model and a reasoning mode (``tasks.route``),
   from the models the *running account* offers. An explicit model wins or fails loudly.
2. **Resolve the conversation** — alias, then topic inside the project, then (conservatively)
   the one recent thread for that project+task. Ambiguity returns candidates, never a guess.
3. **Open it** — navigate to the thread's own URL (not "whatever tab is in front"), or start a
   new conversation for a new thread.
4. **Apply and VERIFY** mode + model before a single character is typed. If the UI disagrees,
   stop with an error: a wrong model that answers anyway is worse than no answer.
5. **Ask**, wait for the turn to settle, and read what the app actually reports afterwards.
6. **Persist** only what the app confirmed, then return one structured result.

Two leases protect the operator's window: a per-thread lease in the registry, and a
process-wide composer lease (the app has exactly one composer, so submissions are serialized
across agents and processes).
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import api as api_mod
from . import registry as registry_mod
from . import tasks
from .driver import Driver, DriverError
from .threads import Registry, ThreadError, artifact_list, thread_url

#: How long a composer lease survives a dead process.
COMPOSER_TTL_S = 900.0


class DelegationError(RuntimeError):
    """A delegation that could not be completed, with the reason and the next step."""

    def __init__(self, message: str, hint: str = "", *, candidates: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.hint = hint
        self.candidates = candidates or []


@dataclass
class Request:
    prompt: str
    task: str = "auto"
    model: str = "auto"
    reasoning: str = "auto"
    mode: str = "auto"
    thread: str | None = None
    topic: str | None = None
    project: str | None = None
    new: bool = False
    timeout: float = 180.0
    out: str | None = None
    force: bool = False
    full: bool = False
    wait: float = 120.0
    #: Which agent session owns the conversation — what a later cleanup is scoped to.
    session: str = ""
    #: Local files to attach to the request (the app reads them as context).
    attach: list[str] = field(default_factory=list)
    #: Connectors to toggle for this request only (in-app checkboxes, never auth flows).
    connectors: list[str] = field(default_factory=list)
    #: ``temporary`` / ``persistent`` / (empty = classify from the task and the call).
    lifecycle: str = ""
    #: ``auto`` (API when a key is configured, otherwise the desktop app), ``cdp`` or ``api``.
    backend: str = "auto"
    #: Download the images an answer references, into ~/.navig/data/perplexity/media/<alias>/.
    media: bool = False
    #: Set to continue a thread that belongs to another project (deliberate reuse only).
    cross_project: bool = False


#: Tasks whose result is a document worth keeping: these default to ``persistent``.
_PERSISTENT_TASKS = frozenset({
    "research", "investigate", "article", "marketing", "social", "naming", "brainstorm",
    "analysis", "compare", "translate", "critique", "second-opinion", "report", "general",
})
#: Tasks that are often a throwaway probe — temporary only when nothing signals otherwise.
_DISPOSABLE_TASKS = frozenset({"rewrite", "structured"})


def classify_lifecycle(
    *,
    task: str,
    prompt: str,
    topic: str | None,
    out: str | None,
    continuing: bool,
    explicit: str = "",
) -> str:
    """Decide whether this conversation is scratch or a keeper.

    A conversation is **temporary** only when every signal agrees it is a probe: a disposable
    task, a short prompt, no topic, no saved output and no continuation. Anything that looks like
    real work (or that a later session may want) is **persistent** — the safe default, because a
    wrongly-deleted conversation is unrecoverable while an extra row costs nothing.
    """
    if explicit:
        if explicit not in ("temporary", "persistent"):
            raise DelegationError(
                f"--lifecycle must be temporary or persistent (got {explicit!r})",
                "archived/deletion_pending are set by the cleanup commands",
            )
        return explicit
    if task in _DISPOSABLE_TASKS and not topic and not out and not continuing and len(prompt) <= 160:
        return "temporary"
    if task in _PERSISTENT_TASKS:
        return "persistent"
    return "persistent"


@dataclass
class Result:
    """The one structured result the CLI prints and the MCP tool returns."""

    payload: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return dict(self.payload)


def project_identity(explicit: str | None = None) -> tuple[str, str]:
    """``(name, path)`` of the project this delegation belongs to.

    The invocation directory, not the process cwd: navig chdirs into the active space, so
    ``Path.cwd()`` would label every project with the space's name.
    """
    if explicit:
        return explicit, ""
    try:
        from navig.platform.paths import invocation_cwd  # noqa: PLC0415

        base = invocation_cwd()
    except ImportError:
        base = Path.cwd()
    return base.name or "unknown", str(base)


def session_identity() -> str:
    """Which agent session this is — what ``threads prune --session`` cleans up later.

    The harness exports its own session id; a standalone run falls back to the pid, so a
    cleanup can still be scoped to "what this process did".
    """
    for key in ("DSH_SESSION_ID", "CLAUDE_SESSION_ID", "NAVIG_SESSION_ID"):
        value = os.environ.get(key)
        if value:
            return str(value)
    return f"pid-{os.getpid()}"


def _composer_lease(wait_s: float) -> tuple[Path, str]:
    """Serialize access to the app's single composer across processes.

    A lock file next to the registry, created with ``O_EXCL`` so two agents cannot both think
    they own the window. Stale locks (a killed agent) are reaped after :data:`COMPOSER_TTL_S`.
    """
    base = Path(os.environ.get("NAVIG_DATA_DIR") or (Path.home() / ".navig" / "data")) / "perplexity"
    base.mkdir(parents=True, exist_ok=True)
    path = base / "composer.lock"
    owner = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    deadline = time.monotonic() + max(1.0, wait_s)
    while time.monotonic() < deadline:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except OSError:
                age = 0.0
            if age > COMPOSER_TTL_S:
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            time.sleep(0.4)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(owner)
        return path, owner
    raise DelegationError(
        "another agent is using the Perplexity composer right now",
        f"waited {int(wait_s)}s for the composer lease; retry, or raise --wait",
    )


def _release(path: Path, owner: str) -> None:
    try:
        if path.read_text(encoding="utf-8").strip() == owner:
            path.unlink()
    except OSError:
        pass


def _write_output(path: str, text: str, *, force: bool) -> str:
    target = Path(path).expanduser()
    if not target.is_absolute():
        try:
            from navig.platform.paths import resolve_user_path  # noqa: PLC0415

            target = resolve_user_path(path)
        except ImportError:
            target = target.resolve()
    if target.exists() and not force:
        raise DelegationError(
            f"{target} already exists",
            "pass --force to overwrite, or choose another --out path",
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return str(target)


def delegate(
    request: Request,
    *,
    driver_factory: Callable[..., Driver] | None = None,
    registry: Registry | None = None,
) -> Result:
    """Run one delegation end to end. Raises :class:`DelegationError` on failure."""
    prompt = (request.prompt or "").strip()
    if not prompt:
        raise DelegationError("nothing to delegate: the prompt is empty")

    factory = driver_factory or Driver  # resolved at call time, so tests can swap it
    reg = registry or Registry()
    project, project_path = project_identity(request.project)
    started = time.monotonic()
    backend = resolve_backend(request.backend)
    if backend == "api":
        return _delegate_api(request, reg, project=project, project_path=project_path,
                             started=started)

    lock_path, lock_owner = _composer_lease(request.wait)
    try:
        with factory(timeout=request.timeout) as driver:
            listing = driver.models()
            if not listing.get("ok"):
                raise DelegationError(
                    listing.get("error") or "the app listed no models",
                    "`navig perplexity status` says what it sees",
                )
            caps = registry_mod.build(
                [*listing["models"], *({"label": g, "gated": True} for g in listing.get("gated") or [])]
            )
            try:
                decision = tasks.route(
                    prompt,
                    task=request.task,
                    models=caps,
                    model=request.model,
                    reasoning=request.reasoning,
                    mode=request.mode,
                    previous_model=None,
                )
            except tasks.RoutingError as exc:
                raise DelegationError(str(exc), exc.hint) from exc

            thread = _resolve_thread(reg, request, project=project, project_path=project_path,
                                     decision=decision)
            notes: list[str] = [
                f"{decision.task.name}: {decision.task.summary}",
                f"model {decision.model.label} ({', '.join(f'{k} {v}' for k, v in decision.model.traits.items())})",
                f"reasoning {decision.reasoning} via {decision.reasoning_via}",
                *decision.notes,
            ]

            # ── open the conversation ────────────────────────────────
            if thread.remote_id:
                try:
                    driver.goto_thread(thread.remote_id)
                except DriverError as exc:
                    # A stored id can age out (`?error=invalidThread`) while the app still lists
                    # the conversation. The title is the durable handle — use it, and re-point
                    # the registry at the id the app just gave us.
                    if not thread.title:
                        raise
                    opened = driver.resume_by_title(thread.title)
                    notes.append(
                        f"the stored id no longer resolved ({exc}); reopened the conversation "
                        f"by its title as {opened['thread']}"
                    )
                    reg.update(thread.alias, remote_id=opened["thread"],
                               url=thread_url(opened["thread"]))
                thread = reg.get(thread.alias)
            else:
                driver.new_thread()

            # ── apply the decision, then prove it ────────────────────
            if decision.mode != "search":
                driver.set_mode(decision.mode)
            model_to_apply = decision.model.label
            if decision.mode == "computer":
                model_to_apply = ""
                if str(request.model).lower() != "auto":
                    raise DelegationError(
                        "Computer mode has no model picker, so --model cannot be honoured",
                        "use --mode search for a model-specific answer",
                    )
                notes.append("computer mode: the app chooses the model, so model_used is unreported")
            else:
                # Research/Learn pick their own model inside the mode; a missing picker there is
                # the mode doing its job, not a failure.
                if model_to_apply and decision.mode in ("research", "learn"):
                    try:
                        driver.set_model(model_to_apply)
                    except DriverError as exc:
                        notes.append(f"no model was applied: {exc}")
                elif model_to_apply:
                    driver.set_model(model_to_apply)
                # "Reasoning" in this build is the model menu's own Thinking switch: flip it to
                # match the routed need (off stays off, on gives the argued, detailed answer).
                if decision.reasoning in ("on", "off") and decision.mode not in ("research", "learn"):
                    try:
                        state = driver.thinking()
                        if state.get("supported"):
                            toggled = driver.set_thinking(decision.reasoning == "on")
                            if toggled.get("ok"):
                                notes.append(
                                    "thinking " + ("on" if decision.reasoning == "on" else "off")
                                    + " via the model menu switch"
                                )
                            else:
                                notes.append(
                                    "could not set Thinking: "
                                    + str(toggled.get("error") or "the switch did not change")
                                )
                    except DriverError as exc:
                        notes.append(f"could not read the Thinking switch: {exc}")
            driver.verify_target(
                model=None if decision.mode in ("research", "learn") else (model_to_apply or None),
                mode=decision.mode,
                thread=thread.remote_id or None,
            )

            # ── attach files and set connectors, then verify again ───
            attachments: list[str] = []
            if request.attach:
                attachments = list(driver.attach_files(request.attach).get("files") or [])
                notes.append("attached: " + ", ".join(attachments))
            connector_state: dict[str, bool] = {}
            connectors_used: list[str] = []
            if request.connectors and thread.remote_id:
                raise DelegationError(
                    "connectors are toggled by the home composer, and this request continues "
                    f"{thread.alias!r}",
                    "start a new conversation for a connector request: --new --topic <topic>",
                )
            if request.connectors:
                toggled = driver.set_connectors(request.connectors)
                connectors_used = list(toggled.get("applied") or [])
                connector_state = dict(toggled.get("previous") or {})
                notes.append("connectors: " + ", ".join(connectors_used))
                driver.verify_target(
                    model=model_to_apply or None,
                    mode=decision.mode,
                    thread=thread.remote_id or None,
                )

            # ── ask, and read what the app reports ───────────────────
            try:
                answer = driver.ask(prompt, timeout=request.timeout)
            finally:
                if connector_state:
                    driver.restore_connectors(connector_state)
            snap = driver.status()
            observed_model = str(snap.get("model") or answer.get("model") or "")
            observed_thread = str(snap.get("thread") or answer.get("thread") or "")
            if not observed_model and model_to_apply:
                # The chip shows a generic label for the app's own router; the model was
                # verified before submitting, so the requested one is the honest answer.
                observed_model = model_to_apply
                notes.append("the app showed no model label; reporting the verified selection")
            if model_to_apply and observed_model and observed_model.lower() != model_to_apply.lower():
                notes.append(
                    f"the app reported model {observed_model!r} after submitting "
                    f"(requested {model_to_apply!r})"
                )

            # ── copy the media the answer shows, if asked ─────────────
            media_files: list[str] = []
            if request.media and decision.mode == "search":
                try:
                    urls = list(driver.answer_image_urls())
                    urls += _image_urls_in_text(str(answer.get("answer") or ""))
                    media_files = _download_media(
                        list(dict.fromkeys(urls)), reg, thread.alias
                    )
                    notes.append("media: " + (", ".join(Path(p).name for p in media_files) or "none"))
                except Exception as exc:  # noqa: BLE001 - media is best effort, never fatal
                    notes.append(f"media copy failed: {exc}")

            # ── persist what actually happened ───────────────────────
            thread_fields = {
                "remote_id": observed_thread or thread.remote_id,
                "task": decision.task.name,
                "model": observed_model or model_to_apply,
                "reasoning": decision.reasoning,
                "mode": decision.mode,
                "last_answer_ref": hashlib.sha1(
                    answer.get("answer", "")[:400].encode("utf-8", "replace")
                ).hexdigest()[:12],
                "turns": thread.turns + 1,
            }
            if not thread.summary:
                thread_fields["summary"] = answer.get("answer", "")[:160].replace("\n", " ")
            if not thread.title:
                # The app lists a conversation by its first prompt: keep exactly that, so a
                # cleanup can find it in the sidebar even after the id stops resolving.
                thread_fields["title"] = str(answer.get("question") or request.prompt)[:200]
            if not thread.session:
                thread_fields["session"] = request.session or session_identity()
            if request.lifecycle:
                thread_fields["lifecycle"] = request.lifecycle
            elif not thread.lifecycle or thread.lifecycle == "persistent":
                # An explicit --lifecycle wins; otherwise keep a temporary classification sticky so
                # a probe is not silently promoted by its next turn.
                thread_fields["lifecycle"] = classify_lifecycle(
                    task=decision.task.name,
                    prompt=prompt,
                    topic=request.topic,
                    out=request.out,
                    continuing=bool(request.thread),
                    explicit=request.lifecycle,
                )
            thread = reg.update(thread.alias, **thread_fields)
            if thread_fields["remote_id"]:
                reg.update(thread.alias, url=thread_url(thread_fields["remote_id"]))

        payload = _payload(
            request=request,
            decision=decision,
            answer=answer,
            thread=thread,
            project=project,
            project_path=project_path,
            observed_model=observed_model,
            observed_thread=thread_fields["remote_id"],
            notes=notes,
            elapsed=time.monotonic() - started,
            attachments=attachments,
            connectors=connectors_used,
        )
        if "media_files" in locals() and media_files:
            payload["media"] = media_files
            # A generated/copied image *is* the result: the turn has no prose to judge.
            payload["success"] = True
            payload["status"] = "completed"
        if request.out:
            text = payload["content"]
            if request.full:
                text = _full_document(payload)
            payload["output_path"] = _write_output(request.out, text, force=request.force)
            # Link the file to its conversation: provenance for the operator, and the reason a
            # cleanup will not discard the conversation that produced it.
            linked = Registry().add_artifact(payload["thread_alias"], payload["output_path"])
            payload["artifacts"] = artifact_list(linked.artifacts)
        return Result(payload)
    except (DriverError, ThreadError) as exc:
        hint = getattr(exc, "hint", "")
        raise DelegationError(str(exc), hint, candidates=getattr(exc, "candidates", [])) from exc
    finally:
        _release(lock_path, lock_owner)


def resolve_backend(requested: str) -> str:
    """``api`` when asked for or when a key exists; the desktop app otherwise."""
    wanted = (requested or "auto").strip().lower()
    if wanted not in ("auto", "api", "cdp"):
        raise DelegationError(f"unknown backend {wanted!r}", "use auto, api or cdp")
    if wanted == "api":
        if not api_mod.available():
            raise DelegationError(
                "no Perplexity API key is configured",
                "set PERPLEXITY_API_KEY (or plugins.perplexity.api_key), or use --backend cdp",
            )
        return "api"
    if wanted == "cdp":
        return "cdp"
    return "api" if api_mod.available() else "cdp"


def _delegate_api(
    request: Request,
    reg: Registry,
    *,
    project: str,
    project_path: str,
    started: float,
) -> Result:
    """One delegation over the official API: route, replay, call, record, return."""
    prompt = (request.prompt or "").strip()
    listing = api_mod.models()
    caps = registry_mod.build(listing["models"])
    try:
        decision = tasks.route(
            prompt,
            task=request.task,
            models=caps,
            model=request.model,
            reasoning=request.reasoning,
            mode="search",
            previous_model=None,
        )
    except tasks.RoutingError as exc:
        raise DelegationError(str(exc), exc.hint) from exc

    backend = api_mod.ApiBackend(timeout=request.timeout)
    backend.require(mode=request.mode, connectors=request.connectors, attachments=request.attach)

    thread = _resolve_thread(reg, request, project=project, project_path=project_path,
                             decision=decision)
    if not thread.backend or thread.backend == "cdp":
        thread = reg.update(thread.alias, backend="api")
    history = api_mod.load_history(thread.alias) if (request.thread or thread.turns) else []

    notes = [
        f"{decision.task.name}: {decision.task.summary}",
        f"backend api · model {decision.model.label} (documented, not discovered)",
        f"reasoning {decision.reasoning} via {decision.reasoning_via}",
        *decision.notes,
    ]
    try:
        answer = backend.ask(prompt, model=decision.model.label, history=history,
                             timeout=request.timeout)
    except api_mod.ApiError as exc:
        raise DelegationError(str(exc), exc.hint) from exc

    api_mod.append_history(thread.alias, prompt, answer.get("answer", ""))
    fields = {
        "model": str(answer.get("model") or decision.model.label),
        "reasoning": decision.reasoning,
        "mode": "search",
        "last_answer_ref": hashlib.sha1(
            str(answer.get("answer") or "")[:400].encode("utf-8", "replace")
        ).hexdigest()[:12],
        "turns": thread.turns + 1,
        "backend": "api",
    }
    if not thread.summary:
        fields["summary"] = str(answer.get("answer") or "")[:160].replace("\n", " ")
    if not thread.title:
        fields["title"] = str(answer.get("question") or prompt)[:200]
    if not thread.session:
        fields["session"] = request.session or session_identity()
    thread = reg.update(thread.alias, **fields)

    payload = _payload(
        request=request,
        decision=decision,
        answer=answer,
        thread=thread,
        project=project,
        project_path=project_path,
        observed_model=str(fields["model"]),
        observed_thread="",
        notes=notes,
        elapsed=time.monotonic() - started,
        attachments=[],
        connectors=[],
    )
    payload["backend"] = "api"
    payload["api_usage"] = answer.get("usage") or {}
    if request.out:
        text = payload["content"]
        if request.full:
            text = _full_document(payload)
        payload["output_path"] = _write_output(request.out, text, force=request.force)
        linked = Registry().add_artifact(payload["thread_alias"], payload["output_path"])
        payload["artifacts"] = artifact_list(linked.artifacts)
    return Result(payload)


def _resolve_thread(
    reg: Registry,
    request: Request,
    *,
    project: str,
    project_path: str,
    decision: tasks.Decision,
) -> Any:
    """The conversation this request belongs to — existing, reused, or freshly created."""
    if request.new:
        return reg.create(
            alias=request.thread or request.topic,
            project=project,
            project_path=project_path,
            topic=request.topic or "",
            task=decision.task.name,
            model=decision.model.label,
            reasoning=decision.reasoning,
            mode=decision.mode,
            lifecycle=request.lifecycle or classify_lifecycle(
                task=decision.task.name,
                prompt=request.prompt,
                topic=request.topic,
                out=request.out,
                continuing=bool(request.thread),
                explicit=request.lifecycle,
            ),
        )

    if request.thread:
        thread = reg.get(request.thread)
        if thread.project and project and thread.project != project:
            if not request.cross_project:
                raise DelegationError(
                    f"conversation {thread.alias!r} belongs to project {thread.project!r}, "
                    f"not {project!r}",
                    "pass --cross-project to reuse it deliberately",
                )
        return thread

    thread = reg.resolve(
        topic=request.topic,
        project=project,
        task=decision.task.name,
        allow_auto=True,
    )
    if thread is not None:
        return thread
    return reg.create(
        alias=request.topic,
        project=project,
        project_path=project_path,
        topic=request.topic or "",
        task=decision.task.name,
        model=decision.model.label,
        reasoning=decision.reasoning,
        mode=decision.mode,
        lifecycle=request.lifecycle or classify_lifecycle(
            task=decision.task.name,
            prompt=request.prompt,
            topic=request.topic,
            out=request.out,
            continuing=bool(request.thread),
            explicit=request.lifecycle,
        ),
    )


def _payload(
    *,
    request: Request,
    decision: tasks.Decision,
    answer: dict[str, Any],
    thread: Any,
    project: str,
    project_path: str,
    observed_model: str,
    observed_thread: str,
    notes: list[str],
    elapsed: float,
    attachments: list[str] | None = None,
    connectors: list[str] | None = None,
) -> dict[str, Any]:
    """One shape, with the previous contract's keys preserved alongside the new ones."""
    content = str(answer.get("answer") or "")
    images = [str(url) for url in (answer.get("images") or [])]
    ok = bool(answer.get("ok", True)) and (bool(content) or bool(images))
    warnings = list(answer.get("warnings") or [])
    return {
        # new contract
        "success": ok,
        "status": "completed" if ok and not answer.get("partial") else ("partial" if content else "failed"),
        "task_type": decision.task.name,
        "task_category": decision.task.category,
        "model_requested": request.model,
        "model_used": observed_model,
        "reasoning_requested": request.reasoning,
        "reasoning_used": decision.reasoning,
        "reasoning_via": decision.reasoning_via,
        "mode": decision.mode,
        "thread_id": observed_thread or thread.remote_id,
        "thread_url": thread_url(observed_thread or thread.remote_id),
        "thread_alias": thread.alias,
        "thread_project": thread.project,
        "content": content,
        "images": images,
        "sources": list(answer.get("sources") or []),
        "attachments": list(attachments or []),
        "connectors_used": list(connectors or []),
        # Which transport answered. This builder is shared by both paths: the
        # API delegate overwrites the key with "api" after building, so the
        # default here is the OTHER path — the desktop app over CDP. (NOT
        # thread.backend: a thread previously used via the API would then
        # report "api" even though CDP just answered.) The CDP path used to
        # omit the key entirely, so `ask --json` could not tell the caller
        # which backend produced the result.
        "backend": "cdp",
        "lifecycle": thread.lifecycle,
        "artifacts": artifact_list(thread.artifacts),
        "elapsed_s": round(elapsed, 1),
        "warnings": warnings,
        "notes": notes,
        "routing": decision.as_dict(),
        # previous contract (kept so existing callers keep working)
        "ok": ok,
        "question": answer.get("question") or request.prompt,
        "answer": content,
        "model": observed_model,
        "thread": observed_thread or thread.remote_id,
        "chars": len(content),
        "project": project,
        "project_path": project_path,
        "output_path": None,
    }


def _full_document(payload: dict[str, Any]) -> str:
    """``--full``: the whole exchange, ready to save — brief, answer, sources."""
    lines = [
        f"# {payload.get('task_type', 'delegation')}",
        "",
        f"**Model:** {payload.get('model_used') or '—'} · "
        f"**Reasoning:** {payload.get('reasoning_used')} · "
        f"**Thread:** `{payload.get('thread_alias')}`",
        "",
        "## Prompt",
        "",
        payload.get("question", ""),
        "",
        "## Content",
        "",
        payload.get("content", ""),
    ]
    if payload.get("sources"):
        lines += ["", "## Sources", ""] + [f"- {url}" for url in payload["sources"]]
    return "\n".join(lines).rstrip() + "\n"


def media_dir(alias: str) -> Path:
    """Where copied media lives for one conversation."""
    base = Path(os.environ.get("NAVIG_DATA_DIR") or (Path.home() / ".navig" / "data"))
    return base / "perplexity" / "media" / alias


#: Markup and links an answer may spell out instead of rendering (models often quote <img> HTML).
_IMAGE_IN_TEXT = re.compile(
    r'(?:<img[^>]*?src=["\'])(https?://[^"\']+)|!\[[^\]]*\]\((https?://[^)]+)\)'
    r'|(https?://[^\s)`"\']+\.(?:png|jpe?g|webp|gif|avif)(?:\?[^\s)`"\']*)?)',
    re.IGNORECASE,
)


def _image_urls_in_text(text: str) -> list[str]:
    """Image URLs an answer wrote as markup or links rather than rendering."""
    found = []
    for match in _IMAGE_IN_TEXT.finditer(text or ""):
        url = next((group for group in match.groups() if group), "")
        if url and url not in found:
            found.append(url)
    return found[:8]


def _download_media(urls: list[str], reg: Registry, alias: str) -> list[str]:
    """Download images the answer shows into the conversation's media folder."""
    if not urls:
        return []
    folder = media_dir(alias)
    folder.mkdir(parents=True, exist_ok=True)
    saved: list[str] = []
    for index, url in enumerate(urls[:8], start=1):
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0 (navig-perplexity)"}
            )
            with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310 - url from the answer
                blob = response.read(8 * 1024 * 1024)
                content_type = str(getattr(response, "headers", {}).get("Content-Type") or "")
            suffix = Path(urllib.parse.urlparse(url).path).suffix
            if not suffix or len(suffix) > 6:
                subtype = content_type.split("/")[-1].split(";")[0].strip().lower()
                suffix = {"jpeg": ".jpg", "svg+xml": ".svg", "x-icon": ".ico"}.get(
                    subtype, f".{subtype}" if subtype else ".img"
                )
            target = folder / f"{index:02d}{suffix}"
            target.write_bytes(blob)
            reg.add_artifact(alias, str(target), kind="image")
            saved.append(str(target))
        except Exception:  # noqa: BLE001 - one bad URL must not stop the others
            continue
    return saved


# ────────────────────────── cleaning up after a session ──────────────────────────


def _delete_in_app(driver: Driver, thread: Any) -> str:
    """Delete the app's copy of a conversation and return the title that was deleted.

    The recorded title is the primary handle — it is what the app's history lists — and the
    stored id is the fallback for the two cases a title cannot cover: a conversation whose row
    another conversation's identical prompt makes ambiguous, or one recorded before titles were
    stored. The id path opens the conversation first, so the row the app marks as current is
    unambiguous even when first prompts repeat.
    """
    title_errors: list[str] = []
    if thread.title:
        try:
            driver.delete_thread(thread.title, expect=thread.title)
            return thread.title
        except DriverError as exc:
            title_errors.append(str(exc))
    if thread.remote_id:
        try:
            driver.goto_thread(thread.remote_id)
            first = driver.first_question()
            if first:
                driver.delete_thread(first, expect=first, prefer_active=True)
                return first
        except DriverError as exc:
            if not title_errors:
                raise
            title_errors.append(str(exc))
    if title_errors:
        raise DriverError(
            title_errors[-1],
            "the recorded title and the stored id both failed; check the app's History",
        )
    raise DriverError(
        "this conversation has no title and no app id",
        "delete it in the app, or pass the sidebar title: `threads delete --title \"…\"`",
    )


def forget(
    threads: list[Any],
    *,
    remote: bool = True,
    dry_run: bool = False,
    force: bool = False,
    driver_factory: Callable[..., Driver] | None = None,
) -> dict[str, Any]:
    """Delete delegated conversations: the app's copy first, then the registry row.

    The policy is enforced here, not only in the CLI: a ``persistent`` or ``archived``
    conversation is refused without ``force``, a conversation with artifacts needs that same
    explicit force, a lease held by another agent blocks it, and a failed app-side delete leaves
    the row in ``deletion_pending`` with the reason — never a silent registry-only removal.
    """
    factory = driver_factory or Driver
    results: list[dict[str, Any]] = []
    if not threads:
        return {"success": True, "deleted": 0, "skipped": 0, "results": []}
    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "deleted": 0,
            "skipped": 0,
            "results": [
                {"alias": t.alias, "title": t.title or "(unknown)", "remote_id": t.remote_id,
                 "action": "would delete"}
                for t in threads
            ],
        }

    reg = Registry()
    driver_cm = factory(timeout=60) if remote else None
    try:
        driver = driver_cm.__enter__() if driver_cm is not None else None
        for thread in threads:
            entry: dict[str, Any] = {"alias": thread.alias, "title": thread.title,
                                     "lifecycle": thread.lifecycle}
            # Re-read: a lease or a lifecycle change may have landed since the scope was read.
            current = reg.find(thread.alias)
            if current is None:
                entry["error"] = "the registry row was already removed"
                results.append(entry)
                continue
            if current.locked_by and (time.time() - float(current.locked_at or 0)) < 600:
                entry["error"] = f"another agent holds this conversation ({current.locked_by})"
                results.append(entry)
                continue
            if not force:
                if current.lifecycle in ("persistent", "archived"):
                    entry["error"] = (
                        f"lifecycle is {current.lifecycle!r} — valuable work is not deleted "
                        "without --force"
                    )
                    results.append(entry)
                    continue
                if artifact_list(current.artifacts):
                    entry["error"] = (
                        "it produced artifacts (" + ", ".join(
                            str(a.get("path")) for a in artifact_list(current.artifacts)[:3]
                        ) + ") — pass --include-artifacts to delete it anyway"
                    )
                    results.append(entry)
                    continue
            if driver is not None and (current.backend or "cdp") == "cdp":
                try:
                    entry["title"] = _delete_in_app(driver, current)
                    entry["app"] = "deleted"
                except DriverError as exc:
                    entry["error"] = str(exc)
                    reg.mark_deletion_pending(thread.alias, str(exc))
                    entry["lifecycle"] = "deletion_pending"
                    results.append(entry)
                    continue
            reg.delete(thread.alias)
            entry["registry"] = "forgotten"
            results.append(entry)
    finally:
        if driver_cm is not None:
            driver_cm.__exit__(None, None, None)

    deleted = sum(1 for r in results if r.get("registry") == "forgotten")
    return {
        "success": deleted == len(threads),
        "deleted": deleted,
        "skipped": len(threads) - deleted,
        "results": results,
    }


def prune_conversations(
    *,
    remote: bool = True,
    dry_run: bool = False,
    driver_factory: Callable[..., Driver] | None = None,
    **scope: Any,
) -> dict[str, Any]:
    """Delete the temporary conversations matching a scope — never protected work.

    The candidate set comes from :meth:`Registry.prune`, which already excludes persistent and
    archived conversations, artifact-bearing ones and conversations another agent holds a lease
    on. ``scope`` may include ``include_persistent`` / ``include_artifacts`` / ``force`` to widen it
    deliberately; the registry honours those flags itself.
    """
    force = bool(scope.pop("force", False))
    try:
        threads = Registry().prune(dry_run=True, **scope)
    except ThreadError as exc:
        raise DelegationError(str(exc), exc.hint) from exc
    if dry_run:
        return forget(threads, remote=remote, dry_run=True)
    return forget(threads, remote=remote, dry_run=False, force=force,
                  driver_factory=driver_factory)
