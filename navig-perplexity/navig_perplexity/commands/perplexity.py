"""``navig perplexity`` — delegate intellectual work to the Perplexity desktop app.

The command surface is deliberately small and composable:

* ``ask``  — any task, routed automatically (``--task``, ``--model``, ``--reasoning``, ``--mode``)
* ``write``— the same engine with an editorial default, for articles and marketing copy
* ``threads`` — the persistent conversation registry: ``list``, ``show``, ``resume``, ``archive``
* ``models`` — what the account can select, with the traits routing actually uses
* ``status`` / ``selftest`` / ``attach`` / ``new`` / ``open`` — the wiring, kept from before

Every command that can fail exits non-zero with a one-line reason and a hint, and ``--json``
returns the same structured payload the MCP tools do (one engine, two front doors).
"""

from __future__ import annotations

import json as _json
import sys
import time
from pathlib import Path

import typer

from navig_sdk import console as ch
from navig_sdk.host import command_name, navig_available

from navig_perplexity import app as appmod
from navig_perplexity import capabilities as caps_mod
from navig_perplexity.driver import Driver, DriverError
from navig_perplexity.engine import DelegationError, Request, delegate
from navig_perplexity.extract import one_line
from navig_perplexity.threads import Registry, ThreadError, artifact_list

CMD = command_name("perplexity", "navig-perplexity")

app = typer.Typer(
    name="perplexity",
    help="Delegate research, writing, marketing and second opinions to the Perplexity desktop app.",
    no_args_is_help=True,
    add_completion=False,
)

threads_app = typer.Typer(
    name="threads",
    help="The persistent conversation registry (survives agent restarts).",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(threads_app, name="threads")


# ────────────────────────── shared helpers ──────────────────────────


def _emit_json(payload: object) -> None:
    ch.console.print_json(_json.dumps(payload, ensure_ascii=False))


def _fail(exc: Exception) -> None:
    ch.error(str(exc))
    hint = getattr(exc, "hint", "")
    if hint:
        ch.dim(hint)
    candidates = getattr(exc, "candidates", None)
    if candidates:
        ch.dim("candidates: " + ", ".join(str(c.get("alias")) for c in candidates[:6]))
    raise typer.Exit(1)


def _read_path(raw: str) -> str:
    """Read a prompt file at a path the operator typed (never ``Path.cwd()``)."""
    try:
        from navig.platform.paths import resolve_user_path  # noqa: PLC0415 - standalone has no navig
    except ImportError:
        path = Path(raw).expanduser()
    else:
        path = resolve_user_path(raw)
    if not path.exists():
        ch.error(f"no such file: {path}")
        ch.dim("a relative path resolves against the directory you ran navig from")
        raise typer.Exit(2)
    if path.is_dir():
        ch.error(f"that is a directory, not a prompt file: {path}")
        raise typer.Exit(2)
    return path.read_text(encoding="utf-8")


def _read_question(argument: str | None, file: str | None) -> str:
    """The prompt from an argument, ``@path``, ``--file``, or stdin (``-``)."""
    if file:
        return _read_path(file)
    if argument is None or argument == "-":
        if sys.stdin is not None and not sys.stdin.isatty():
            return sys.stdin.read()
        raise typer.BadParameter("give a prompt, @file, --file PATH, or pipe it on stdin")
    if argument.startswith("@"):
        return _read_path(argument[1:])
    return argument


def _delegate(
    prompt: str,
    *,
    task: str,
    model: str,
    reasoning: str,
    mode: str,
    continue_: str | None,
    topic: str | None,
    project: str | None,
    new: bool,
    timeout: float,
    out: str | None,
    force: bool,
    full: bool,
    wait: float,
    cross_project: bool,
    attach: tuple[str, ...] = (),
    connectors: tuple[str, ...] = (),
    lifecycle: str = "",
    backend: str = "auto",
    media: bool = False,
) -> dict:
    request = Request(
        prompt=prompt,
        task=task,
        model=model,
        reasoning=reasoning,
        mode=mode,
        thread=continue_,
        topic=topic,
        project=project,
        new=new,
        timeout=timeout,
        out=out,
        force=force,
        full=full,
        wait=wait,
        cross_project=cross_project,
        attach=list(attach),
        connectors=list(connectors),
        lifecycle=lifecycle,
        backend=backend,
        media=media,
    )
    return delegate(request).as_dict()


def _print_result(result: dict, *, quiet: bool) -> None:
    content = result.get("content") or ""
    if content:
        ch.console.print(content)
    images = result.get("images") or []
    if images and not content:
        ch.info(f"the app answered with {len(images)} generated image(s):")
        for url in images:
            ch.dim(f"  {url}")
    for path in result.get("media") or []:
        ch.success(f"saved {path}")
    if quiet:
        return
    meta = [
        result.get("task_type") or "?",
        result.get("model_used") or "?",
        f"reasoning {result.get('reasoning_used')}",
        str(result.get("thread_alias") or "—"),
        f"{result.get('elapsed_s')}s",
    ]
    if result.get("sources"):
        meta.append(f"{len(result['sources'])} source(s)")
    if result.get("output_path"):
        meta.append(f"saved {result['output_path']}")
    ch.dim("— " + " · ".join(meta) + "   (--json for the structured result)")


# ────────────────────────── ask / write ──────────────────────────


@app.command("ask")
def ask(
    prompt: str = typer.Argument(None, help="The work. Use @file or - (stdin) for long prompts."),
    file: str = typer.Option(None, "--file", "-f", help="Read the prompt from a file."),
    task: str = typer.Option(
        "auto", "--task", "-t",
        help="auto|research|investigate|article|marketing|social|naming|brainstorm|analysis|compare|"
             "translate|critique|second-opinion|report|rewrite|structured",
    ),
    model: str = typer.Option("auto", "--model", "-m", help="auto, or a model label from `models`."),
    reasoning: str = typer.Option("auto", "--reasoning", "-r", help="auto|on|off."),
    thinking: bool = typer.Option(None, "--thinking/--no-thinking",
                                  help="Force the model's own Thinking switch on or off."),
    mode: str = typer.Option("auto", "--mode", help="auto|search|research|computer."),
    continue_: str = typer.Option(None, "--continue", "-c", help="Continue this conversation alias."),
    topic: str = typer.Option(None, "--topic", help="Subject label: reuse the thread for this topic."),
    project: str = typer.Option(None, "--project", help="Project identity (default: this repo's name)."),
    new: bool = typer.Option(False, "--new", "-n", help="Start a fresh conversation."),
    timeout: float = typer.Option(180.0, "--timeout", help="Give up after this many seconds."),
    out: str = typer.Option(None, "--out", "-o", help="Save the result to this path."),
    force: bool = typer.Option(False, "--force", help="Overwrite --out if it exists."),
    full: bool = typer.Option(False, "--full", help="With --out, write brief + content + sources."),
    wait: float = typer.Option(120.0, "--wait", help="Seconds to wait for a busy composer."),
    cross_project: bool = typer.Option(False, "--cross-project", help="Reuse a thread from another project."),
    attach: list[str] = typer.Option(None, "--attach", "-a", help="Attach a local file (PDF, doc, image, code…) as context. Repeatable."),
    connector: list[str] = typer.Option(None, "--connector", help="Toggle an already-authorized app connector for this request. Repeatable."),
    lifecycle: str = typer.Option("", "--lifecycle", help="temporary|persistent — defaults from the task."),
    backend: str = typer.Option("auto", "--backend", help="auto|cdp|api — API when a key is configured."),
    media: bool = typer.Option(False, "--media", help="Copy the images the answer shows to the conversation's media folder."),
    open_: bool = typer.Option(False, "--open/--no-open",
                               help="Open the answer as a document in Typora."),
    editor: str = typer.Option("", "--editor",
                               help="typora|default|<path> — what opens the document."),
    json_out: bool = typer.Option(False, "--json", help="Structured result (same shape as the MCP tool)."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Print the content only."),
) -> None:
    """Delegate any task; model, reasoning mode and conversation are chosen for you.

        navig perplexity ask "Investigate why the build is slow"
        navig perplexity ask "Compare three architectures" --task compare --json
        navig perplexity ask @brief.md --task marketing --out launch.md
        navig perplexity ask "Summarise this contract" --attach ./contract.pdf
        navig perplexity ask "What is in our Figma file?" --connector Figma
    """
    text = _read_question(prompt, file)
    try:
        result = _delegate(
            text, task=task, model=model,
            reasoning=("on" if thinking else "off") if thinking is not None else reasoning,
            mode=mode, continue_=continue_,
            topic=topic, project=project, new=new, timeout=timeout, out=out, force=force,
            full=full, wait=wait, cross_project=cross_project, attach=tuple(attach or ()),
            connectors=tuple(connector or ()), lifecycle=lifecycle, backend=backend, media=media,
        )
    except DelegationError as exc:
        _fail(exc)

    result = _open_document(result, open_it=open_, editor=editor, force=force)
    if json_out:
        _emit_json(result)
        raise typer.Exit(0 if result.get("success") else 1)
    _print_result(result, quiet=quiet)
    opened = result.get("opened") or {}
    if opened:
        if opened.get("ok"):
            from navig_perplexity import editor as _editor_mod

            ch.success(_editor_mod.describe(opened))
        else:
            ch.warning(str(opened.get("error") or "the document was not opened"))
            if opened.get("hint"):
                ch.dim(str(opened["hint"]))
    if not result.get("success"):
        raise typer.Exit(1)


@app.command("image")
def image(
    subject: str = typer.Argument(None, help="What the image should show. @file / --file / - also work."),
    file: str = typer.Option(None, "--file", "-f", help="Read a full image prompt from a file."),
    out: str = typer.Option(None, "--out", "-o", help="Copy the generated image here."),
    aspect: str = typer.Option("16:9", "--aspect", help="16:9 | 1:1 | 3:4 | 4:3 | 9:16."),
    style: str = typer.Option("none", "--style", help="none|dark-premium|cartoon|clay|isometric|memphis|brutalist|editorial|retro-y2k, or a style description."),
    text: str = typer.Option("", "--text", help="Exact words to render in the image."),
    no_text: bool = typer.Option(False, "--no-text", help="Force no lettering (the default unless --text)."),
    reference: str = typer.Option(None, "--reference", "-r",
                                  help="Attach an image and use it as the visual reference (edit/restyle)."),
    variants: int = typer.Option(1, "--variants", "-n", min=1, max=6,
                                 help="Generate this many distinct variations (1–6)."),
    continue_: str = typer.Option(None, "--continue", "-c", help="Continue this conversation (revise the image)."),
    topic: str = typer.Option(None, "--topic", help="Conversation alias (default: derived from the subject)."),
    model: str = typer.Option("auto", "--model", "-m"),
    backend: str = typer.Option("auto", "--backend", help="auto|cdp|api — image generation is desktop-only."),
    timeout: float = typer.Option(240.0, "--timeout"),
    force: bool = typer.Option(False, "--force", help="Overwrite --out if it exists."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Generate an image with Perplexity and copy it here.

    The app generates when the *prompt* asks for an image (no menu entry, no image model), so this
    command writes that prompt for you, waits for the image answer, downloads the file and links it
    to the conversation. Desktop app only — the API cannot generate images.

        navig perplexity image "a red panda asleep on a branch, cinematic light"
        navig perplexity image "NAVIG Recall hero" --style dark-premium --aspect 16:9 --out hero.png
        navig perplexity image "kraken mascot" --style cartoon --variants 3
        navig perplexity image "make it night, neon signs" --reference ./poster.png --out night.png
    """
    from navig_perplexity import images as images_mod

    reference_path: Path | None = None
    if reference:
        reference_path = _resolve_typed_path(reference)
        if not reference_path.is_file():
            _fail(DelegationError(f"reference not found: {reference_path}",
                                  "pass an image the app can upload (png/jpg/webp)"))
    try:
        subject_text = _read_path(file) if file else _read_question(subject, None)
        if reference_path is not None and not subject_text:
            subject_text = "restyle the attached image, keeping its subject and composition"
        request = images_mod.ImageRequest(
            subject=subject_text,
            aspect=aspect,
            style=style,
            text=text,
            no_text=no_text,
        )
        prompt = request.prompt()
        if reference_path is not None:
            prompt = (f"Use the attached image as the visual reference. "
                      f"Keep its subject and composition; apply this change: {subject_text}")
    except images_mod.ImagePromptError as exc:
        _fail(exc)
    topic_name = topic or f"image-{images_mod.slug(subject_text or 'image')}"
    attach = (str(reference_path),) if reference_path is not None else ()
    results: list[dict] = []
    errors: list[str] = []
    for index in range(1, variants + 1):
        variation_prompt = prompt
        if index > 1:
            variation_prompt = (
                f"Generate a distinctly different variation #{index} of this image request: change the "
                f"composition, lighting and framing while keeping the same subject and style.\n\n{prompt}")
        # Each variation gets its own conversation, so the app downloads its own image (a continued
        # conversation would return the first image again instead of a new file).
        variation_topic = continue_ if index == 1 and continue_ else (
            topic_name if index == 1 else f"{topic_name}-v{index}")
        try:
            result = _delegate(
                variation_prompt, task="marketing", model=model, reasoning="auto", mode="auto",
                continue_=continue_ if index == 1 else None,
                topic=None if (continue_ and index == 1) else variation_topic, project=None,
                new=not (continue_ and index == 1), timeout=timeout, out=None, force=False, full=False,
                wait=120.0, cross_project=False, attach=attach, backend=backend, media=True,
            )
            source = images_mod.media_first(result)
        except (DelegationError, images_mod.ImagePromptError) as exc:
            errors.append(f"variation {index}: {exc}")
            if index == 1:
                _fail(exc)
            continue
        results.append({"result": result, "source": source})
    if not results:
        _fail(DelegationError("no variation produced an image", "; ".join(errors)[:400]))
    last = results[-1]["result"]
    payload = dict(last)
    payload["media"] = [item["source"] for item in results]
    payload["variants"] = len(results)
    if errors:
        payload["variant_errors"] = errors
    if out:
        import shutil

        from navig_perplexity.engine import _write_output

        copies: list[str] = []
        for index, item in enumerate(results, start=1):
            target_out = out
            if len(results) > 1:
                out_path = _resolve_typed_path(out)
                target_out = str(out_path.with_name(f"{out_path.stem}-v{index}{out_path.suffix or '.png'}"))
            try:
                target = _write_output(target_out, "", force=force)  # resolves + refuses to clobber
            except DelegationError as exc:
                _fail(exc)
            shutil.copyfile(item["source"], target)
            copies.append(str(target))
        payload["output_path"] = copies[-1]
        payload["outputs"] = copies
        registry = Registry()
        for copy in copies:
            registry.add_artifact(str(payload.get("thread_alias")), copy, kind="image")
        payload["artifacts"] = registry.get(str(payload.get("thread_alias"))).as_dict()["artifacts"]
    if json_out:
        _emit_json(payload)
        raise typer.Exit(0 if payload.get("success") else 1)
    for item in results:
        ch.success(f"generated {item['source']}")
    for copy in payload.get("outputs") or []:
        ch.success(f"copied to {copy}")
    if not payload.get("outputs"):
        ch.dim("kept in the media folder — pass --out <path> to put it where you want it")
    ch.dim(
        f"conversation: {payload.get('thread_alias')} · continue it with "
        f"{CMD} image --continue {payload.get('thread_alias')} \"change the background\"")

@app.command("write")
def write(
    brief: str = typer.Argument(None, help="What to write. @file / --file / - also work."),
    file: str = typer.Option(None, "--file", "-f"),
    task: str = typer.Option(
        "article", "--task", "-t", help="article|marketing|social|report|translate|rewrite."
    ),
    model: str = typer.Option("auto", "--model", "-m"),
    reasoning: str = typer.Option("auto", "--reasoning", "-r"),
    thinking: bool = typer.Option(None, "--thinking/--no-thinking",
                                  help="Force the model's own Thinking switch on or off."),
    mode: str = typer.Option("auto", "--mode"),
    continue_: str = typer.Option(None, "--continue", "-c", help="Revise in this conversation."),
    topic: str = typer.Option(None, "--topic"),
    project: str = typer.Option(None, "--project"),
    new: bool = typer.Option(False, "--new", "-n"),
    timeout: float = typer.Option(240.0, "--timeout"),
    out: str = typer.Option(None, "--out", "-o", help="Write the finished piece here."),
    force: bool = typer.Option(False, "--force"),
    full: bool = typer.Option(
        True, "--full/--content-only", help="Include brief + sources in the saved file."
    ),
    wait: float = typer.Option(120.0, "--wait"),
    cross_project: bool = typer.Option(False, "--cross-project"),
    attach: list[str] = typer.Option(None, "--attach", "-a", help="Attach a local file as context."),
    lifecycle: str = typer.Option("", "--lifecycle", help="temporary|persistent — defaults to persistent."),
    backend: str = typer.Option("auto", "--backend", help="auto|cdp|api — API when a key is configured."),
    open_: bool = typer.Option(False, "--open/--no-open",
                               help="Open the written document in Typora to read it."),
    editor: str = typer.Option("", "--editor",
                               help="typora|default|<path> — what opens the document."),
    json_out: bool = typer.Option(False, "--json"),
    quiet: bool = typer.Option(False, "--quiet", "-q"),
) -> None:
    """Write something publication-shaped: an article, launch copy, a report.

        navig perplexity write "Write an article about spatial browsers" --out article.md
        navig perplexity write "Launch copy for NAVIG Anchor" --task marketing --json
        navig perplexity write "Make the intro shorter" --continue anchor-article
    """
    text = _read_question(brief, file)
    try:
        result = _delegate(
            text, task=task, model=model, reasoning=reasoning, mode=mode, continue_=continue_,
            topic=topic, project=project, new=new, timeout=timeout, out=out, force=force,
            full=full, wait=wait, cross_project=cross_project, attach=tuple(attach or ()),
            lifecycle=lifecycle or "persistent", backend=backend,
        )
    except DelegationError as exc:
        _fail(exc)

    result = _open_document(result, open_it=open_, editor=editor, force=force)
    result = _open_document(result, open_it=open_, editor=editor, force=force)
    if json_out:
        _emit_json(result)
        raise typer.Exit(0 if result.get("success") else 1)
    _print_result(result, quiet=quiet)
    opened = result.get("opened") or {}
    if opened:
        if opened.get("ok"):
            from navig_perplexity import editor as _editor_mod

            ch.success(_editor_mod.describe(opened))
        else:
            ch.warning(str(opened.get("error") or "the document was not opened"))
            if opened.get("hint"):
                ch.dim(str(opened["hint"]))
    opened = result.get("opened") or {}
    if opened:
        if opened.get("ok"):
            from navig_perplexity import editor as _editor_mod

            ch.success(_editor_mod.describe(opened))
        else:
            ch.warning(str(opened.get("error") or "the document was not opened"))
            if opened.get("hint"):
                ch.dim(str(opened["hint"]))
    if not result.get("success"):
        raise typer.Exit(1)


# ────────────────────────── the registry ──────────────────────────


@threads_app.command("list")
def threads_list(
    project: str = typer.Option(None, "--project", help="Only this project."),
    session: str = typer.Option(None, "--session", help="Only this agent session's conversations."),
    lifecycle: str = typer.Option(None, "--lifecycle", help="temporary|persistent|archived|deletion_pending."),
    all_: bool = typer.Option(False, "--all", help="Include archived conversations."),
    limit: int = typer.Option(20, "--limit", "-n"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Conversations this machine has delegated, newest first."""
    rows = Registry().list(project=project, include_archived=all_, lifecycle=lifecycle,
                           session=session, limit=limit)
    if json_out:
        _emit_json({"ok": True, "threads": rows})
        return
    if not rows:
        ch.info("No delegated conversations yet.")
        ch.dim(f'start one: {CMD} ask "…" --topic <topic>')
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Alias", no_wrap=True, style="cyan")
    table.add_column("Lifecycle", no_wrap=True)
    table.add_column("Model", no_wrap=True)
    table.add_column("Turns", no_wrap=True, justify="right")
    table.add_column("Last used", no_wrap=True)
    table.add_column("Files", no_wrap=True, justify="right")
    marks = {
        "temporary": "[yellow]temporary[/yellow]",
        "persistent": "[green]persistent[/green]",
        "archived": "[dim]archived[/dim]",
        "deletion_pending": "[red]delete?[/red]",
    }
    for row in rows:
        last = str(row.get("last_used_at") or "")[:10]
        table.add_row(
            str(row.get("alias")),
            marks.get(str(row.get("lifecycle")), str(row.get("lifecycle") or "—")),
            one_line(str(row.get("model") or "—"), 22),
            str(row.get("turns") or 0),
            last,
            str(len(row.get("artifacts") or [])),
        )
    ch.console.print(table)
    ch.dim(
        f'continue one with {CMD} ask "…" --continue <alias>   ·   '
        f"inspect: {CMD} threads show <alias>   ·   --project filters by repo"
    )


@threads_app.command("show")
def threads_show(
    alias: str = typer.Argument(..., help="Conversation alias."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """One conversation's identity, state and last result reference."""
    try:
        thread = Registry().get(alias)
    except ThreadError as exc:
        _fail(exc)
    data = thread.as_dict()
    if json_out:
        _emit_json({"ok": True, "thread": data})
        return
    ch.console.print(f"[bold]{data['alias']}[/bold]  ({data['status']})")
    ch.kv("project", data.get("project") or "—")
    ch.kv("topic", data.get("topic") or "—")
    ch.kv("task", data.get("task") or "—")
    ch.kv("model", data.get("model") or "—")
    ch.kv("reasoning", data.get("reasoning") or "—")
    ch.kv("turns", data.get("turns"))
    ch.kv("thread", data.get("url") or data.get("remote_id") or "—")
    ch.kv("title", data.get("title") or "—")
    ch.kv("session", data.get("session") or "—")
    ch.kv("lifecycle", data.get("lifecycle") or "—")
    ch.kv("last used", data.get("last_used_at") or "—")
    if data.get("summary"):
        ch.kv("summary", one_line(str(data["summary"]), 120))
    if data.get("artifacts"):
        for artifact in data["artifacts"]:
            ch.kv("artifact", f"{artifact.get('path')} ({artifact.get('bytes')} B)")
    if data.get("deletion_error"):
        ch.kv("delete failed", one_line(str(data["deletion_error"]), 120))
    ch.dim(f'continue: {CMD} ask "…" --continue {data["alias"]}')


@threads_app.command("resume")
def threads_resume(
    alias: str = typer.Argument(..., help="Conversation alias."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Reopen a registry thread in the app (and mark it active)."""
    registry = Registry()
    try:
        thread = registry.get(alias)
        if not thread.remote_id and not thread.title:
            raise ThreadError(f"{alias!r} has no app thread yet — it was never answered")
        with Driver() as driver:
            try:
                if not thread.remote_id:
                    raise DriverError("this thread has no stored id")
                driver.goto_thread(thread.remote_id)
            except DriverError:
                # The stored id aged out but the app still lists the conversation by title.
                if not thread.title:
                    raise
                opened = driver.resume_by_title(thread.title)
                registry.update(alias, remote_id=opened["thread"],
                                url=f"http://perplexity.localhost/search/{opened['thread']}")
            snap = driver.status()
        registry.resume(alias)
        thread = registry.get(alias)
    except (ThreadError, DriverError) as exc:
        _fail(exc)
    payload = {"ok": True, "alias": alias, "thread": thread.remote_id, "model": snap.get("model", "")}
    if json_out:
        _emit_json(payload)
        return
    ch.success(f"resumed {alias} · {snap.get('model') or '—'} · {thread.remote_id}")
    ch.dim(f'next: {CMD} ask "…" --continue {alias}')


@threads_app.command("archive")
def threads_archive(
    alias: str = typer.Argument(..., help="Conversation alias."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Hide a conversation from automatic selection (its remote history is untouched)."""
    try:
        thread = Registry().archive(alias)
    except ThreadError as exc:
        _fail(exc)
    if json_out:
        _emit_json({"ok": True, "thread": thread.as_dict()})
        return
    ch.success(f"archived {alias}")
    ch.dim("its Perplexity history is unchanged; `threads list --all` still shows it")


# ── cleaning up after a session ──────────────────────────────────────────


def _parse_age(raw: str) -> float:
    """``7d`` / ``12h`` / ``30m`` / ``90`` (seconds) → seconds."""
    text = str(raw or "").strip().lower()
    try:
        if text.endswith("d"):
            return float(text[:-1]) * 86400
        if text.endswith("h"):
            return float(text[:-1]) * 3600
        if text.endswith("m"):
            return float(text[:-1]) * 60
        if text.endswith("s"):
            return float(text[:-1])
        return float(text)
    except ValueError as exc:
        raise typer.BadParameter(f"not an age: {raw!r} (use 7d, 12h, 30m or seconds)") from exc


def _preview(targets: list, *, verb: str) -> None:
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Alias", no_wrap=True, style="cyan")
    table.add_column("Title")
    table.add_column("Session", no_wrap=True)
    for thread in targets:
        table.add_row(
            thread.alias,
            one_line(thread.title or "(no title — the app's copy cannot be located)", 64),
            thread.session or "—",
        )
    ch.console.print(table)
    ch.info(f"{len(targets)} conversation(s) {verb}")


def _report_cleanup(result: dict, *, json_out: bool) -> None:
    if json_out:
        _emit_json(result)
        raise typer.Exit(0 if result.get("success") else 1)
    for entry in result.get("results") or []:
        if entry.get("error"):
            ch.error(f"{entry['alias']}: {entry['error']}")
        else:
            ch.success(f"deleted {entry['alias']} — {one_line(str(entry.get('title') or ''), 70)}")
    deleted = int(result.get("deleted") or 0)
    skipped = int(result.get("skipped") or 0)
    if deleted:
        ch.dim(f"{deleted} conversation(s) removed from Perplexity and the registry")
    if skipped:
        ch.dim(f"{skipped} left in place — they were not confirmed deleted")
        raise typer.Exit(1)


@threads_app.command("delete")
def threads_delete(
    aliases: list[str] = typer.Argument(None, help="Alias(es) from `threads list`."),
    title: str = typer.Option(None, "--title", help="Match the conversation by its sidebar title."),
    registry_only: bool = typer.Option(False, "--registry-only", help="Forget the row; keep the app's history."),
    force: bool = typer.Option(False, "--force", help="Allow deleting a persistent/archived conversation or one with artifacts."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do the deletion (otherwise it is only previewed)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Delete delegated conversations from the app AND the registry.

    A cleanup, not a bulk eraser: it only touches conversations NAVIG recorded, deletes the
    app's copy by the title the history lists, and refuses when the row is ambiguous.
        navig perplexity threads delete anchor-branding --yes
        navig perplexity threads delete --title "Reply with exactly one word: alpha" --yes
        navig perplexity threads prune            # preview this session's conversations
    """
    from navig_perplexity.engine import DelegationError, forget

    registry = Registry()
    targets = []
    try:
        for alias in aliases or []:
            targets.append(registry.get(alias))
        if title:
            targets.extend(registry.prune(dry_run=True, title_like=title,
                                          include_archived=True))
    except ThreadError as exc:
        _fail(exc)

    if not targets and title:
        # A conversation the app has but the registry does not (an older build, another agent,
        # a row whose id aged out): the sidebar title is enough to delete it — deliberately.
        try:
            with Driver() as driver:
                row = driver.find_row(title)
                if not yes:
                    ch.info(f'would delete the app conversation "{one_line(row["title"], 80)}" '
                            "(not in the registry) — pass --yes to do it")
                    return
                driver.delete_thread(str(row["title"]), expect=str(row["title"]))
        except DriverError as exc:
            _fail(exc)
        if json_out:
            _emit_json({"success": True, "deleted": 1, "skipped": 0,
                        "results": [{"alias": "", "title": row["title"], "app": "deleted"}]})
        else:
            ch.success(f'deleted "{one_line(str(row["title"]), 70)}"')
        return

    if not targets:
        ch.error("nothing matched" if title or aliases else "name a conversation (alias or --title)")
        ch.dim(f"list them: {CMD} threads list --all")
        raise typer.Exit(1)

    if not yes:
        _preview(targets, verb="would be deleted (pass --yes to do it)")
        protected = [t for t in targets if t.lifecycle in ("persistent", "archived")
                     or artifact_list(t.artifacts)]
        if protected:
            ch.dim(
                f"{len(protected)} of them are persistent/archived or produced artifacts — "
                "they need --force"
            )
        return
    try:
        result = forget(targets, remote=not registry_only, force=force)
    except DelegationError as exc:
        _fail(exc)
    _report_cleanup(result, json_out=json_out)


@threads_app.command("prune")
def threads_prune(
    session: str = typer.Option(None, "--session", help="This agent session's conversations (default: the current session)."),
    project: str = typer.Option(None, "--project", help="Only conversations delegated for this repo."),
    older_than: str = typer.Option(None, "--older-than", help="Only conversations last used before this age (7d, 12h)."),
    title: str = typer.Option(None, "--title", help="Only conversations whose title contains this."),
    include_persistent: bool = typer.Option(False, "--include-persistent", help="Also consider persistent/archived conversations (needs --force)."),
    include_artifacts: bool = typer.Option(False, "--include-artifacts", help="Also consider conversations that produced files."),
    force: bool = typer.Option(False, "--force", help="Delete even persistent/archived conversations."),
    registry_only: bool = typer.Option(False, "--registry-only", help="Forget the rows; keep the app's history."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would go, delete nothing."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do the deletion."
                             " Without it you get a preview."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Delete the **temporary** conversations a session (or a project) left behind.

    Only scratch work is eligible: persistent and archived conversations, conversations that
    produced artifacts, and conversations another agent holds are always left alone unless you
    widen the scope explicitly. Preview is the default.
        navig perplexity threads prune                      # preview this session's scratch
        navig perplexity threads prune --yes                # delete it
        navig perplexity threads prune --project navig --yes
        navig perplexity threads prune --include-persistent --force --yes
    """
    from navig_perplexity.engine import DelegationError, forget, session_identity

    scope: dict = {}
    if session:
        scope["session"] = session
    if project:
        scope["project"] = project
    if older_than:
        scope["older_than_s"] = _parse_age(older_than)
    if title:
        scope["title_like"] = title
    if not scope:
        scope["session"] = session_identity()

    registry = Registry()
    try:
        targets = registry.prune(dry_run=True, include_persistent=include_persistent,
                                 include_artifacts=include_artifacts, **scope)
    except ThreadError as exc:
        _fail(exc)
    # What the policy protected, so a skipped valuable conversation is visible rather than silent.
    kept = [row for row in registry.list(include_archived=True, limit=200)
            if (not scope.get("session") or row.get("session") == scope["session"])
            and (not scope.get("project") or row.get("project") == scope["project"])
            and row.get("alias") not in {t.alias for t in targets}]
    if not targets:
        ch.info("Nothing disposable to clean up for that scope.")
        if kept:
            ch.dim(f"{len(kept)} conversation(s) were kept — persistent, archived or with artifacts: "
                   + ", ".join(str(row["alias"]) for row in kept[:8]))
        return

    if dry_run or not yes:
        label = ", ".join(f"{key}={value}" for key, value in scope.items())
        ch.dim(f"scope: {label} · only temporary conversations without artifacts are eligible")
        _preview(targets, verb="would be deleted (pass --yes to do it)")
        if kept:
            ch.dim("kept: " + ", ".join(str(row["alias"]) for row in kept[:8]))
        return
    try:
        result = forget(targets, remote=not registry_only, force=force)
    except DelegationError as exc:
        _fail(exc)
    _report_cleanup(result, json_out=json_out)


@threads_app.command("set-lifecycle")
def threads_set_lifecycle(
    alias: str = typer.Argument(..., help="Conversation alias."),
    lifecycle: str = typer.Argument(..., help="temporary|persistent|archived|deletion_pending."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Classify a conversation, so cleanup knows whether it is scratch or a keeper."""
    try:
        thread = Registry().set_lifecycle(alias, lifecycle)
    except ThreadError as exc:
        _fail(exc)
    if json_out:
        _emit_json({"ok": True, "thread": thread.as_dict()})
        return
    ch.success(f"{alias} → {thread.lifecycle}")
    ch.dim("temporary = cleanup may delete it · persistent = protected · archived = kept for history")


@threads_app.command("sessions")
def threads_sessions(
    limit: int = typer.Option(20, "--limit", "-n"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Which agent sessions left conversations behind, and how many."""
    from navig_perplexity.engine import session_identity

    rows = Registry().session_summary()[:limit]
    current = session_identity()
    if json_out:
        _emit_json({"ok": True, "current": current, "sessions": rows})
        return
    if not rows:
        ch.info("No delegated conversations yet.")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("", no_wrap=True)
    table.add_column("Session", no_wrap=True, style="cyan")
    table.add_column("Threads", no_wrap=True, justify="right")
    table.add_column("Last used", no_wrap=True)
    for row in rows:
        mark = "[green]●[/green]" if row["session"] == current else " "
        table.add_row(mark, row["session"] or "[dim](before sessions were tracked)[/dim]",
                      str(row["threads"]), str(row["last_used"])[:16].replace("T", " "))
    ch.console.print(table)
    ch.dim(f"clean up a session: {CMD} threads prune --session <id> --yes")


@threads_app.command("sidebar")
def threads_sidebar(
    limit: int = typer.Option(15, "--limit", "-n"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """What the app's own sidebar currently shows (not the registry)."""
    try:
        with Driver() as driver:
            rows = driver.threads(limit=limit)
    except DriverError as exc:
        _fail(exc)
    if json_out:
        _emit_json({"ok": True, "threads": rows})
        return
    if not rows:
        ch.info("The app's sidebar shows no conversations.")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("#", no_wrap=True, justify="right")
    table.add_column("Conversation")
    for row in rows:
        table.add_row(str(row["index"]), one_line(row["title"], 90))
    ch.console.print(table)
    ch.dim(f"open one by index: {CMD} open <#>")


# ────────────────────────── models / status ──────────────────────────


@app.command("models")
def models(
    capabilities: bool = typer.Option(False, "--capabilities", "-c", help="Show routing traits."),
    backend: str = typer.Option("auto", "--backend", help="auto|cdp|api — which transport's models to list."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """What this account can select, and what each model is good at."""
    from navig_perplexity import api as api_mod
    from navig_perplexity.engine import resolve_backend

    if (backend or "auto").strip().lower() == "api":
        # The API's model list is its documented contract, not a discovery: no key needed to read it.
        result = api_mod.models()
        chosen = "api"
    else:
        try:
            chosen = resolve_backend(backend)
        except DelegationError as exc:
            _fail(exc)
    if chosen == "api":
        result = api_mod.models()
    else:
        try:
            with Driver() as driver:
                result = driver.models()
        except DriverError as exc:
            _fail(exc)

    if json_out:
        _emit_json(result)
        raise typer.Exit(0 if result.get("ok") else 1)
    if not result.get("ok"):
        ch.error(result.get("error") or "could not read the model menu")
        raise typer.Exit(1)

    caps = {c["label"]: c for c in result.get("capabilities") or []}
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("", no_wrap=True)
    table.add_column("Model", no_wrap=True, style="cyan")
    if capabilities:
        table.add_column("Thinks", no_wrap=True)
        table.add_column("Write", no_wrap=True, justify="right")
        table.add_column("Reason", no_wrap=True, justify="right")
        table.add_column("Research", no_wrap=True, justify="right")
        table.add_column("Speed", no_wrap=True, justify="right")
    table.add_column("Note")
    for row in result["models"]:
        mark = "[green]●[/green]" if row.get("current") else " "
        cap = caps.get(row["label"]) or {}
        cells = [mark, row["label"]]
        if capabilities:
            traits = cap.get("traits") or {}
            cells += [
                "[green]yes[/green]" if cap.get("thinking") else "[dim]no[/dim]",
                str(traits.get("writing", "—")),
                str(traits.get("reasoning", "—")),
                str(traits.get("research", "—")),
                str(traits.get("speed", "—")),
            ]
        cells.append(row["detail"] or "")
        table.add_row(*cells)
    for label in result.get("gated") or []:
        cells = ["[dim]🔒[/dim]", f"[dim]{label}[/dim]"]
        if capabilities:
            cells += ["[dim]—[/dim]"] * 5
        cells.append("[dim]gated tier on this account[/dim]")
        table.add_row(*cells)
    ch.console.print(table)
    ch.info(
        f"current: [bold]{result.get('current') or '—'}[/bold] · switch with {CMD} model \"<name>\" · "
        f"routing traits: {CMD} models --capabilities"
    )


@app.command("capabilities")
def capabilities(
    refresh: bool = typer.Option(False, "--refresh", help="Probe the running app again."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """What this build and account actually expose — modes, connectors, uploads, images.

    Every row carries the evidence it came from; a capability the app does not show is reported
    as unsupported rather than assumed. Cached for a day unless --refresh.
    """
    record = caps_mod.load()
    if refresh or not caps_mod.is_fresh(record):
        try:
            with Driver() as driver:
                probe = driver.capability_probe()
        except DriverError as exc:
            _fail(exc)
        caps_mod.save(caps_mod.build_from_probe(probe))
        record = caps_mod.load()

    rows = record.get("capabilities") or []
    if json_out:
        _emit_json({"ok": True, "probed_at": record.get("probed_at"), "capabilities": rows})
        return
    from rich.table import Table

    marks = {
        caps_mod.VERIFIED: "[green]● verified[/green]",
        caps_mod.GATED: "[yellow]◐ gated[/yellow]",
        caps_mod.UNSUPPORTED: "[dim]○ unsupported[/dim]",
        caps_mod.UNVERIFIED: "[yellow]? unverified[/yellow]",
    }
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("", no_wrap=True)
    table.add_column("Capability", no_wrap=True, style="cyan")
    table.add_column("Kind", no_wrap=True)
    table.add_column("Evidence")
    for cap in rows:
        table.add_row(marks.get(str(cap.get("status")), str(cap.get("status"))),
                      str(cap.get("name")), str(cap.get("kind")), one_line(str(cap.get("evidence")), 78))
    ch.console.print(table)
    ch.dim(
        "probed " + str(record.get("probed_at") and
                        time.strftime("%Y-%m-%d %H:%M", time.localtime(record["probed_at"]))) +
        f" · refresh with {CMD} capabilities --refresh · connectors: {CMD} connectors"
    )


@app.command("connectors")
def connectors(
    refresh: bool = typer.Option(False, "--refresh", help="Probe the live menu again."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """The app connectors this account can toggle for a request (--connector <name>)."""
    record = caps_mod.load()
    if refresh or not caps_mod.is_fresh(record):
        try:
            with Driver() as driver:
                probe = driver.capability_probe()
        except DriverError as exc:
            _fail(exc)
        caps_mod.save(caps_mod.build_from_probe(probe))
        record = caps_mod.load()
    rows = [cap for cap in record.get("capabilities") or []
            if str(cap.get("name", "")).startswith("connector:")]
    if json_out:
        _emit_json({"ok": True, "connectors": [{"name": cap["name"].split(":", 1)[1],
                                                "status": cap["status"],
                                                "limitations": cap.get("limitations", "")}
                                               for cap in rows]})
        return
    if not rows:
        ch.info("This account exposes no connector toggles.")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Connector", no_wrap=True, style="cyan")
    table.add_column("", no_wrap=True)
    table.add_column("Note")
    for cap in rows:
        name = cap["name"].split(":", 1)[1]
        mark = ("[green]●[/green]" if cap.get("status") == caps_mod.VERIFIED
                else "[yellow]◐[/yellow]")
        table.add_row(name, mark, one_line(str(cap.get("limitations") or ""), 60))
    ch.console.print(table)
    ch.dim(f"use one for a single request: {CMD} ask \"…\" --connector Figma")


@app.command("backend")
def backend(
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Which transport a delegation would use, and what it can do."""
    from navig_perplexity import api as api_mod
    from navig_perplexity.engine import resolve_backend

    key = api_mod.api_key()
    app_ok = False
    app_error = ""
    try:
        with Driver() as driver:
            app_ok = bool(driver.status().get("ok"))
    except DriverError as exc:
        app_error = str(exc)
    chosen = resolve_backend("auto")
    payload = {
        "ok": True,
        "chosen": chosen,
        "api": {"configured": bool(key), "key_hint": (f"{key[:6]}…{key[-4:]}" if len(key) > 12 else "set"),
                "models": [m["label"] for m in api_mod.models()["models"]]},
        "cdp": {"attachable": app_ok, "error": app_error},
    }
    if json_out:
        _emit_json(payload)
        return
    ch.console.print(f"delegations use [bold]{chosen}[/bold] right now")
    ch.kv("api", "[green]key configured[/green]" if key else "[dim]no key (set PERPLEXITY_API_KEY)[/dim]")
    ch.kv("app", "[green]attachable[/green]" if app_ok else f"[yellow]not usable[/yellow] {app_error[:60]}")
    ch.dim(
        "api: text + citations, documented models, transcript-replay continuation, no modes/"
        "connectors/files · cdp: the full app surface (modes, connectors, uploads, cleanup) · "
        "force one with --backend api|cdp"
    )


@app.command("capture")
def capture(
    out: str = typer.Option(None, "--out", "-o", help="Where to write the PNG (default: the data dir)."),
    full_page: bool = typer.Option(False, "--full-page", help="Capture the whole page, not the window."),
    alias: str = typer.Option(None, "--alias", help="Link the PNG to this conversation's artifacts."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Copy the Perplexity window here — a PNG of the app, linked to its conversation.

    This is the CDP-only way to get an image out of the app: the build has no image generation,
    but it can be captured, and the answer's own embedded images can be copied with
    `ask --media`.
    """
    from navig_perplexity.engine import media_dir

    target = out or str(media_dir(alias or "capture") / time.strftime("capture-%Y%m%d-%H%M%S.png"))
    try:
        with Driver() as driver:
            snap = driver.status()
            result = driver.screenshot(target, full_page=full_page)
            thread_id = str(snap.get("thread") or "")
    except DriverError as exc:
        _fail(exc)
    if not result.get("ok"):
        ch.error(f"the screenshot was not written to {target}")
        raise typer.Exit(1)
    linked = ""
    if alias:
        try:
            Registry().add_artifact(alias, result["path"], kind="screenshot")
            linked = alias
        except ThreadError as exc:
            _fail(exc)
    elif thread_id:
        for row in Registry().list(include_archived=True, limit=200):
            if row.get("remote_id") == thread_id:
                Registry().add_artifact(str(row["alias"]), result["path"], kind="screenshot")
                linked = str(row["alias"])
                break
    if json_out:
        _emit_json({**result, "thread": thread_id, "linked_thread": linked})
        return
    ch.success(f"captured {result['bytes']} B → {result['path']}")
    if linked:
        ch.dim(f"linked to conversation {linked}")


@app.command("status")
def status(json_out: bool = typer.Option(False, "--json", help="Machine-readable output.")) -> None:
    """Is the app attachable, what thread is open, which model, and is a composer busy?"""
    info = appmod.status()
    if json_out:
        payload = dict(info)
        if info.get("port"):
            try:
                with Driver() as driver:
                    payload["session"] = driver.status()
            except DriverError as exc:
                payload["session_error"] = str(exc)
        _emit_json(payload)
        # Same contract as the human view: unattachable or unusable is a failure.
        if payload.get("session_error") or not payload.get("ok"):
            raise typer.Exit(1)
        return

    usable = True
    if info.get("port"):
        driver_info = {}
        error = ""
        try:
            with Driver() as driver:
                driver_info = driver.status()
        except DriverError as exc:
            error = str(exc)
        if error:
            ch.warning(f"port {info['port']} answers, but the window is not usable: {error}")
            usable = False
        else:
            model = driver_info.get("model") or "—"
            ch.console.print(
                f"[green]● attached[/green] · port {info['port']} · model [bold]{model}[/bold]"
            )
            thread = driver_info.get("thread") or "—"
            ch.info(f"  thread   {thread}  ({driver_info.get('questions', 0)} question(s) on screen)")
            if driver_info.get("busy"):
                ch.warning("  an answer is still streaming")
    elif info.get("running"):
        ch.warning("○ Perplexity is running, but not attachable (no debug port)")
    else:
        ch.info("○ Perplexity is not running")
    if info.get("exe"):
        ch.dim(f"  app      {info['exe']}")
    if info.get("hint"):
        ch.dim(info["hint"])
    if not info.get("ok") or not usable:
        raise typer.Exit(1)


@app.command("model")
def model(
    name: str = typer.Argument(None, help="Model to select. Omit to show the current one."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Show or change the model the composer will use (explicit, not routed)."""
    if name is None:
        try:
            with Driver() as driver:
                listing = driver.models()
        except DriverError as exc:
            _fail(exc)
        if json_out:
            _emit_json({"ok": True, "current": listing.get("current")})
            return
        ch.info(f"current model: [bold]{listing.get('current') or '—'}[/bold]")
        return

    try:
        with Driver() as driver:
            result = driver.set_model(name)
    except DriverError as exc:
        _fail(exc)
    if json_out:
        _emit_json(result)
        return
    ch.success(f"model → [bold]{result['model']}[/bold]")


@app.command("new")
def new_chat(json_out: bool = typer.Option(False, "--json")) -> None:
    """Start a fresh conversation in the app (the current one stays in the sidebar)."""
    try:
        with Driver() as driver:
            result = driver.new_thread()
    except DriverError as exc:
        _fail(exc)
    if json_out:
        _emit_json(result)
        raise typer.Exit(0 if result.get("ok") else 1)
    if not result.get("ok"):
        ch.error(result.get("error") or "could not start a new chat")
        raise typer.Exit(1)
    ch.success("new conversation")
    ch.dim(f'next: {CMD} ask "…" --topic <topic>')


@app.command("open")
def open_thread(
    index: int = typer.Argument(..., help="Index from `threads sidebar`."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Open a conversation from the app's sidebar by index."""
    try:
        with Driver() as driver:
            result = driver.open_thread(index)
    except DriverError as exc:
        _fail(exc)
    if json_out:
        _emit_json(result)
        raise typer.Exit(0 if result.get("ok") else 1)
    if not result.get("ok"):
        ch.error(result.get("error") or "could not open that conversation")
        raise typer.Exit(1)
    ch.success(f"opened: {one_line(str(result.get('title') or ''), 80)}")


@app.command("attach")
def attach(
    port: int = typer.Option(appmod.DEFAULT_PORT, "--port", "-p", help="Debug port to open."),
    wait: float = typer.Option(30.0, "--wait", help="Seconds to wait for the port to open."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Launch the app with a debug port (or report the port it already has)."""
    result = appmod.launch(port=port, wait_s=wait)
    if json_out:
        _emit_json(result)
        raise typer.Exit(0 if result.get("ok") else 1)
    if not result.get("ok"):
        ch.error(result.get("error", "could not attach"))
        if result.get("hint"):
            ch.dim(result["hint"])
        for step in result.get("next") or []:
            ch.dim(f"  · {step}")
        raise typer.Exit(1)
    ch.success(result.get("note") or f"attachable on port {result['port']}")
    ch.dim(f'next: {CMD} ask "…"   ·   {CMD} models --capabilities')


@app.command("selftest")
def selftest(
    probe: bool = typer.Option(
        False, "--ask", help="Also send one tiny question (writes a real conversation)."
    ),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Verify the whole path: port, window, composer, models, modes, registry."""
    checks: list[dict[str, object]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})

    info = appmod.status()
    exe = info.get("exe")
    check("app installed", bool(info.get("installed")), Path(str(exe)).name if exe else "not found")
    check(
        "debug port",
        bool(info.get("port")),
        f"port {info.get('port')}" if info.get("port") else info.get("hint") or "",
    )
    try:
        registry = Registry()
        check("thread registry", registry.path.exists(), str(registry.path))
    except Exception as exc:  # noqa: BLE001 - a broken registry is a finding, not a crash
        check("thread registry", False, str(exc)[:120])
    if info.get("port"):
        try:
            with Driver(timeout=60) as driver:
                snap = driver.status()
                check("window", bool(snap.get("ok")), snap.get("url", ""))
                check(
                    "composer",
                    bool(snap.get("ready")),
                    "contenteditable present" if snap.get("ready") else "missing",
                )
                listing = driver.models()
                check(
                    "model picker",
                    bool(listing.get("models")),
                    f"{len(listing.get('models') or [])} selectable",
                )
                thinking = [
                    c["label"]
                    for c in listing.get("capabilities") or []
                    if c.get("thinking") and not c.get("gated")
                ]
                check("reasoning-capable model", bool(thinking), ", ".join(thinking) or "none selectable")
                mode = driver.mode()
                check("mode readable", mode in ("search", "computer", "research", "learn"), mode)
                try:
                    probe = driver.capability_probe()
                    caps = caps_mod.build_from_probe(probe)
                    verified = [c.name for c in caps if c.status == caps_mod.VERIFIED]
                    connectors = [c.name for c in caps if c.name.startswith("connector:")
                                  and c.status == caps_mod.VERIFIED]
                    check("capabilities probed", bool(verified), f"{len(verified)} verified")
                    check("connectors", bool(connectors), f"{len(connectors)} toggle(s)")
                    check("file upload", any(c.name == "file_upload" and c.status == caps_mod.VERIFIED
                                             for c in caps), "hidden file input present")
                    caps_mod.save(caps)
                except DriverError as exc:
                    check("capabilities probed", False, str(exc)[:80])
                if probe:
                    answer = driver.ask("Reply in one short line: what is 17 * 23?", timeout=90)
                    check("ask", bool(answer.get("answer")), one_line(str(answer.get("answer") or ""), 60))
        except DriverError as exc:
            check("window", False, str(exc))

    ok = all(bool(c["ok"]) for c in checks)
    if json_out:
        _emit_json({"ok": ok, "checks": checks})
        raise typer.Exit(0 if ok else 1)
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("", no_wrap=True)
    table.add_column("Check", no_wrap=True)
    table.add_column("Detail")
    for c in checks:
        dot = "[green]✓[/green]" if c["ok"] else "[red]✗[/red]"
        table.add_row(dot, str(c["check"]), str(c["detail"]))
    ch.console.print(table)
    if ok:
        ch.success("the full path works")
    else:
        ch.error("something is not wired")
        if navig_available():
            ch.dim(f"try: {CMD} status   ·   {CMD} attach")
        raise typer.Exit(1)


@app.command("research")
def research(
    question: str = typer.Argument(None, help="The research question. @file / --file / - also work."),
    file: str = typer.Option(None, "--file", "-f", help="Read the question from a file."),
    out: str = typer.Option(None, "--out", "-o", help="Write the report here."),
    topic: str = typer.Option(None, "--topic", help="Conversation alias."),
    continue_: str = typer.Option(None, "--continue", "-c"),
    model: str = typer.Option("auto", "--model", "-m"),
    timeout: float = typer.Option(600.0, "--timeout", help="Deep Research can run for minutes."),
    force: bool = typer.Option(False, "--force"),
    backend: str = typer.Option("cdp", "--backend", help="cdp only: the API has no research mode."),
    open_: bool = typer.Option(False, "--open/--no-open",
                               help="Open the report in Typora when it is written."),
    editor: str = typer.Option("", "--editor",
                               help="typora|default|<path> — what opens the report."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Run a Deep Research question and save the report.

    Deep Research is slow on purpose (one live run answered in ~25-40 s with 40 sources; long
    questions take minutes), so this uses a longer default timeout and writes the report to
    ``--out``. It is a desktop-app capability: the API cannot select modes.
    """
    if backend != "cdp":
        _fail(DelegationError("Deep Research needs the desktop app",
                              "drop --backend api; the API cannot select modes"))
    try:
        prompt = _read_path(file) if file else _read_question(question, None)
    except DelegationError as exc:
        _fail(exc)
    try:
        result = _delegate(
            prompt, task="research", model=model, reasoning="auto", mode="research",
            continue_=continue_, topic=topic or (None if continue_ else "research"),
            project=None, new=not continue_, timeout=timeout, out=out, force=force,
            full=True, wait=120.0, cross_project=False, backend=backend, media=False,
        )
    except DelegationError as exc:
        _fail(exc)
    result = _open_document(result, open_it=open_, editor=editor, force=force)
    if json_out:
        _emit_json(result)
        raise typer.Exit(0 if result.get("success") else 1)
    _print_result(result, quiet=False)
    opened = result.get("opened") or {}
    if opened.get("ok"):
        from navig_perplexity import editor as _editor_mod

        ch.success(_editor_mod.describe(opened))
    elif opened:
        ch.warning(str(opened.get("error") or "the report was not opened"))
    ch.dim(
        f"mode: {result.get('mode')} · {result.get('elapsed_s')}s · "
        f"{len(result.get('sources') or [])} sources"
    )


def _resolve_typed_path(value: str) -> Path:
    """Resolve an operator-typed path where they typed it (never the active space)."""
    try:
        from navig.platform.paths import resolve_user_path  # noqa: PLC0415 - standalone fallback

        return resolve_user_path(value)
    except ImportError:  # pragma: no cover - standalone install without core
        import os

        return Path(os.path.expanduser(value)).resolve()


def _brief_dir(value: str) -> Path:
    """The brief directory: a typed --out resolved the way navig resolves operator paths."""
    if not value:
        return Path.home() / ".navig" / "brief"
    try:
        from navig.platform.paths import resolve_user_path  # noqa: PLC0415 - standalone fallback

        return resolve_user_path(value)
    except ImportError:  # pragma: no cover - standalone install without core
        import os

        return Path(os.path.expanduser(value)).resolve()


def _open_document(result: dict, *, open_it: bool, editor: str, force: bool) -> dict:
    """Open the produced document (and save it when there is no --out yet)."""
    from navig_perplexity import editor as editor_mod

    if not open_it:
        return result
    path = str(result.get("output_path") or "")
    if not path:
        from navig_perplexity.engine import media_dir

        alias = str(result.get("thread_alias") or "document")
        folder = Path(media_dir(alias)) / "docs"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = folder / f"{stamp}-{alias}.md"
        target.write_text(str(result.get("content") or ""), encoding="utf-8")
        path = str(target)
        result["output_path"] = path
        try:
            Registry().add_artifact(alias, path, kind="document")
        except Exception:  # noqa: BLE001 - an artifact is a convenience, not the result
            pass
    try:
        opened = editor_mod.open_document(path, editor=editor)
    except editor_mod.EditorError as exc:
        result["opened"] = {"ok": False, "error": str(exc), "hint": exc.hint}
        return result
    result["opened"] = opened
    return result


def _need_yes(flag: bool, what: str) -> None:
    if not flag:
        ch.warning(f"{what} changes the account — pass --yes to do it")
        raise typer.Exit(1)


@app.command("artifacts")
def artifacts(
    pull: str = typer.Option(None, "--pull", help="Copy the artifact images into this directory."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """List the app's Artifacts (reports, images, presentations) and optionally copy images out."""
    from navig_perplexity import computer, engine

    try:
        with Driver(timeout=90) as d:
            d.open_route(computer.ARTIFACTS)
            surface = d.surface("artifacts")
            cards = [computer.artifact_from_text(text) for text in surface.get("cards") or []]
            files: list[str] = []
            if pull:
                urls = [str(u) for u in (d.page.evaluate(
                    r"""() => [...document.querySelectorAll('main img')]
                        .filter((img) => img.getBoundingClientRect().width >= 120)
                        .map((img) => img.currentSrc || img.src)
                        .filter((src) => src && !src.startsWith('data:'))""") or [])]
                if not urls:
                    raise DelegationError(
                        "there are no artifact images to copy",
                        "Artifacts is empty until Computer produces something: "
                        "run a Computer task first",
                    )
                registry = Registry()
                saved = engine._download_media(list(dict.fromkeys(urls)), registry, "artifacts")
                files = []
                if saved:
                    import shutil
                    from pathlib import Path as _Path

                    target = _Path(pull).expanduser()
                    target.mkdir(parents=True, exist_ok=True)
                    for one in saved:
                        dest = target / _Path(one).name
                        shutil.copyfile(one, dest)
                        files.append(str(dest))
    except DelegationError as exc:
        _fail(exc)
    payload = computer.Surface(route=computer.ARTIFACTS, ok=True, items=cards,
                               empty=bool(surface.get("empty")),
                               note=str(surface.get("text") or "")[:200])
    payload_files = files if pull else []
    if json_out:
        data = payload.as_dict()
        data["media"] = payload_files
        _emit_json(data)
        return
    if not cards:
        ch.info("no artifacts yet")
        ch.dim("Computer has not produced any reports, images or presentations on this account")
        return
    for card in cards:
        ch.console.print(f"  {card.name}  [dim]{card.kind} {card.meta}[/dim]")
    for path in payload_files:
        ch.success(f"copied {path}")


@app.command("skills")
def skills(
    search: str = typer.Option("", "--search", "-s", help="Filter the catalogue by text."),
    install: str = typer.Option(None, "--install", help="Install the skill whose name starts with this."),
    yes: bool = typer.Option(False, "--yes", help="Confirm the install."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Read the Skills catalogue (or install one) on the app's Computer page."""
    from navig_perplexity import computer

    try:
        with Driver(timeout=90) as d:
            d.open_route(computer.SKILLS)
            if install:
                _need_yes(yes, f"Installing {install!r}")
                # The catalogue is paginated: find the card with the page's own search first.
                d.search_skills(install)
                result = d.install_skill(install)
                state = result.get("state") or {}
                text = " ".join(str(state.get(k) or "") for k in ("text", "body"))
                if not result.get("ok"):
                    raise DelegationError(result.get("error") or "install failed")
                if computer.credits_needed(text):
                    raise DelegationError(computer.parse_install_failure(text))
                installed = [computer.skill_from_text(card)
                             for card in (d.surface("skills").get("cards") or [])]
                payload = {"installed": install, "skills": [s.__dict__ for s in installed]}
                if json_out:
                    _emit_json(payload)
                else:
                    ch.success(f"installed {install}")
                return
            if search:
                typed = d.search_skills(search)
                if not typed.get("ok"):
                    raise DelegationError(typed.get("error") or "could not search the catalogue")
            surface = d.surface("skills")
            cards = [computer.skill_from_text(text) for text in surface.get("cards") or []]
    except DelegationError as exc:
        _fail(exc)
    if search:
        needle = search.lower()
        cards = [c for c in cards if needle in (c.name + " " + c.summary).lower()]
    if json_out:
        _emit_json({"count": len(cards), "items": [c.__dict__ for c in cards],
                    "empty": bool(surface.get("empty")), "text": str(surface.get("text") or "")[:300]})
        return
    if not cards:
        ch.info(f"no skills matched {search!r}" if search else "no skills found on the page")
        return
    for skill in cards:
        who = f" [dim]by {skill.author}[/dim]" if skill.author else ""
        state = " [green]installed[/green]" if skill.installed else ""
        ch.console.print(f"  {skill.name}{who}{state}")
        if skill.summary:
            ch.dim(f"      {skill.summary[:120]}")
    ch.dim(f"{len(cards)} skill(s) · install one with: {CMD} skills --install \"<name>\" --yes")


@app.command("automations")
def automations(
    templates: bool = typer.Option(False, "--templates", help="Show only the suggested templates."),
    create: str = typer.Option(None, "--create", help="Ask the app to create this automation."),
    yes: bool = typer.Option(False, "--yes", help="Confirm the create."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Manage the app's scheduled Automations (recurring research that delivers results)."""
    from navig_perplexity import computer, dom

    try:
        with Driver(timeout=240) as d:
            d.open_route(computer.AUTOMATIONS)
            if create:
                _need_yes(yes, "Creating an automation")
                if not d.click_label("Create"):
                    raise DelegationError("the Automations page has no Create button")
                deadline = time.monotonic() + 180.0
                state: dict = {}
                while time.monotonic() < deadline:
                    state = d.page.evaluate(dom.SURFACE_TEXT)
                    text = " ".join(str(state.get(k) or "") for k in ("text", "body"))
                    if computer.credits_needed(text):
                        raise DelegationError(computer.parse_install_failure(text),
                                              "add Computer credits, or use research + your own scheduler")
                    if "awaiting response" not in text.lower() and len(text) > 120:
                        break
                    time.sleep(1.0)
                payload = {"created": create, "state": state}
                if json_out:
                    _emit_json(payload)
                else:
                    ch.success("asked the app to create the automation")
                    ch.dim(str(state.get("text") or "")[:300])
                return
            surface = d.surface("automations")
            cards = [computer.automation_from_text(text) for text in surface.get("cards") or []]
    except DelegationError as exc:
        _fail(exc)
    if templates:
        cards = [c for c in cards if c.title]
    if json_out:
        _emit_json({"count": len(cards), "items": [c.__dict__ for c in cards],
                    "text": str(surface.get("text") or "")[:400]})
        return
    if not cards:
        ch.info("no automations yet — the page shows suggested templates only")
        ch.dim(f"create one with: {CMD} automations --create \"monitor X weekly\" --yes")
        return
    for automation in cards:
        ch.console.print(f"  {automation.title}")
        if automation.description:
            ch.dim(f"      {automation.description[:130]}")
    ch.dim(f"{len(cards)} automation(s) · new: {CMD} automations --create \"<what it should do>\" --yes")


@app.command("comet")
def comet(
    question: str = typer.Argument(None, help="What to ask the sidebar. @file / --file / - also work."),
    file: str = typer.Option(None, "--file", "-f", help="Read the question from a file."),
    page: str = typer.Option(
        "", "--page", help="Activate the tab whose URL contains this (a full URL opens a new tab)."
    ),
    port: int = typer.Option(0, "--port", "-p", help="Comet's debug port (0 = find it)."),
    timeout: float = typer.Option(180.0, "--timeout"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Ask Comet's sidebar assistant — it sees the page you are looking at.

    Comet ships a Copilot-style Perplexity sidebar on every page. It is a normal page target
    (``/sidecar?copilot=true``) with the same composer markup as the app, so the sidebar can be
    driven over CDP: ``--page`` activates the tab the question is about (or opens it), then the
    question goes to the assistant with that page's context.
    """
    from navig_perplexity import sidebar

    try:
        prompt = _read_path(file) if file else _read_question(question, None)
    except DelegationError as exc:
        _fail(exc)
    result = sidebar.ask(prompt, port=(port or None), page=page, timeout=timeout)
    if json_out:
        _emit_json(result)
        raise typer.Exit(0 if result.get("ok") else 1)
    if not result.get("ok"):
        ch.error(result.get("error") or "the sidebar did not answer")
        if result.get("hint"):
            ch.dim(result["hint"])
        raise typer.Exit(1)
    ch.console.print(result.get("answer") or "")
    if result.get("sources"):
        ch.dim(f"{len(result['sources'])} source(s) · {result.get('elapsed_s')}s · {result.get('page')}")


@app.command("open")
def open_(
    path: str = typer.Argument(..., help="Markdown (or any) document to open."),
    editor: str = typer.Option("", "--editor",
                               help="typora|default|<path> — what opens the document."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Open a document in Typora — the place to read the long texts Perplexity writes.

    Typora has no CDP endpoint, so this is a detached launch: the file opens, the command returns.

        navig perplexity open ./docs/provenance.md
        navig perplexity open report.md --editor default
    """
    from navig_perplexity import editor as editor_mod

    try:
        state = editor_mod.open_document(path, editor=editor)
    except editor_mod.EditorError as exc:
        ch.error(str(exc))
        if exc.hint:
            ch.dim(exc.hint)
        raise typer.Exit(1) from exc
    if json_out:
        _emit_json(state)
        return
    ch.success(editor_mod.describe(state))


@app.command("brief")
def brief(
    topics_file: str = typer.Argument(None, help="Markdown file with one topic per line (or @file)."),
    topic: list[str] = typer.Option(None, "--topic", help="A topic inline (repeatable)."),
    out_dir: str = typer.Option("", "--out", "-o",
                                help="Directory for the brief (default: ~/.navig/brief)."),
    research: bool = typer.Option(False, "--research",
                                  help="Answer every topic with Deep Research (slower, cited)."),
    open_: bool = typer.Option(False, "--open/--no-open", help="Open the brief in Typora."),
    telegram: bool = typer.Option(False, "--telegram/--no-telegram", "--send/--no-send",
                                  help="Send the brief to Telegram and NAVIG OS."),
    language: str = typer.Option("", "--language",
                                 help="Write the brief in this language (default: user.language)."),
    providers: str = typer.Option("", "--providers",
                                  help="Who may answer, in order (default: perplexity,google,web)."),
    telegram_chat: str = typer.Option("", "--telegram-chat",
                                      help="Chat id / @username (default: the configured owner)."),
    editor: str = typer.Option("", "--editor", help="typora|default|<path>."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Generate the daily brief: one answer per topic, one dated document.

    One command a scheduler can run: each topic is delegated (search by default, Deep Research with
    --research), the answers and their sources are assembled into a single Markdown file, saved under
    --out (or ~/.navig/brief), and with --send delivered to Telegram and NAVIG OS. Perplexity is
    started when it is closed; when it cannot answer, Google and then a web search do. Exits 1 when
    nobody could answer any topic.
    """
    from navig_perplexity import brief as brief_mod
    from navig_perplexity.providers import Chain, parse_order

    text = ""
    if topics_file:
        text = _read_path(topics_file)
    elif topic:
        text = "\n".join(f"- {item}" for item in topic)
    parsed = brief_mod.parse_topics(text)
    if not parsed:
        _fail(DelegationError(
            "no topics: pass a Markdown list or --topic",
            'navig perplexity brief topics.md --open   (lines like "- research: AI provenance")',
        ))
    try:
        chain = Chain(parse_order(providers))
    except ValueError as exc:
        _fail(exc)
    language = language.strip() or brief_mod.operator_language() or ""
    note = brief_mod.answer_note(language)
    items = []
    for entry in parsed:
        wants_research = research or entry["kind"] == "research"

        def ask_perplexity(topic_text: str = f"{entry['topic']}\n\n{note}".strip(), deep: bool = wants_research) -> dict:
            return _delegate(
                topic_text, task="research" if deep else "article",
                model="auto", reasoning="auto", mode="research" if deep else "search",
                continue_=None, topic=None, project=None, new=True,
                timeout=600.0 if deep else 240.0, out=None, force=False,
                full=True, wait=120.0, cross_project=False, backend="auto", media=False,
            )

        answer = chain.answer(entry["topic"], research=wants_research, perplexity=ask_perplexity,
                              note=note)
        reasons = "; ".join(f"{a['provider']}: {a['error']}" for a in answer["attempts"])
        if not answer["provider"]:
            answer["content"] = f"_{brief_mod.words(language)['failed'].format(reasons=reasons)}_"
        elif note:
            answer["title"], answer["content"] = brief_mod.split_title(answer["content"])
        if reasons and not json_out:
            ch.warning(f"{entry['topic']}: {reasons}")
        items.append({**entry, "kind": "research" if wants_research else entry["kind"], **answer})
    answered = sum(1 for item in items if item["provider"])
    folder = _brief_dir(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d")
    # A run where nobody answered must not replace a good brief from earlier the same day.
    target = folder / f"{stamp}-brief{'' if answered else '-failed'}.md"
    target.write_text(brief_mod.brief_markdown(stamp, items, language=language), encoding="utf-8")
    payload = {"ok": bool(answered), "path": str(target), "topics": len(items), "answered": answered,
               "items": [{"topic": item["topic"], "kind": item["kind"], "provider": item["provider"],
                          "chars": len(item["content"]) if item["provider"] else 0,
                          "attempts": item["attempts"]} for item in items]}
    opened: dict = {}
    editor_mod = None
    if open_ and answered:
        from navig_perplexity import editor as editor_mod

        try:
            opened = editor_mod.open_document(str(target), editor=editor)
            payload["opened"] = opened
        except editor_mod.EditorError as exc:
            payload["opened"] = {"ok": False, "error": str(exc), "hint": exc.hint}
    if telegram:
        from navig_perplexity import telegram as telegram_mod

        try:
            delivery = telegram_mod.deliver_brief(target, chat=telegram_chat)
        except telegram_mod.TelegramError as exc:
            payload["telegram"] = {"ok": False, "error": str(exc), "hint": exc.hint}
            if not json_out:
                ch.warning(f"Telegram delivery failed: {exc}")
                if exc.hint:
                    ch.dim(exc.hint)
        else:
            payload["telegram"] = delivery
            if not json_out:
                where = [name for name, there in (("Telegram", delivery.get("sent")),
                                                  ("NAVIG OS", delivery.get("feed"))) if there]
                if where:
                    ch.success(f"sent to {' and '.join(where)}")
                if delivery.get("reason"):
                    ch.info(str(delivery["reason"]))
    if json_out:
        _emit_json(payload)
    elif answered:
        ch.success(f"brief saved to {target} ({answered} of {len(items)} topic(s) answered)")
    else:
        ch.error(f"nobody could answer any topic; the reasons are in {target}")
    if not answered:
        raise typer.Exit(1)
    if json_out:
        return
    if opened.get("ok") and editor_mod is not None:
        ch.success(editor_mod.describe(opened))
    ch.dim(f"next: {CMD} brief topics.md --research   ·   schedule it with Windows Task Scheduler")

