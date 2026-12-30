"""navig-google commands: grounded AI answers from Google Search."""

from __future__ import annotations

import json
import sys
from typing import Any

import typer
from navig_sdk import console as ch

from navig_google import client

CMD = "navig google"
app = typer.Typer(
    name="google",
    help="AI answers grounded in Google Search (Gemini API, cited) — the sanctioned route.",
    no_args_is_help=True,
    add_completion=False,
)


def _fail(exc: client.GoogleError) -> None:
    ch.error(str(exc))
    if exc.hint:
        ch.dim(exc.hint)
    raise typer.Exit(1)


def _read_typed_file(value: str) -> str:
    """Read an operator-typed path where they typed it (navig chdirs into the active space)."""
    import os
    from pathlib import Path

    try:
        from navig.platform.paths import resolve_user_path  # noqa: PLC0415 - standalone fallback

        path = resolve_user_path(value)
    except ImportError:  # pragma: no cover - standalone install without core
        path = Path(os.path.expanduser(value)).resolve()
    return path.read_text(encoding="utf-8")


def _json_out(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=1) + "\n")


@app.command("ask")
def ask(
    question: str = typer.Argument(..., help="The question. @file / --file / - also work."),
    file: str = typer.Option(None, "--file", "-f", help="Read the question from a file."),
    model: str = typer.Option(client.DEFAULT_MODEL, "--model", "-m",
                              help="Gemini model (default: gemini-3.5-flash-lite)."),
    no_grounding: bool = typer.Option(False, "--no-grounding",
                                      help="Ask without Google Search grounding (model knowledge only)."),
    timeout: float = typer.Option(60.0, "--timeout"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Ask Google's AI, grounded in Google Search, with the sources it used.

        navig google ask "What is the current AI-provenance standard?"
        navig google ask @question.md --json
    """
    text = question
    if file:
        try:
            text = _read_typed_file(file)
        except OSError as exc:
            ch.error(f"could not read {file}: {exc}")
            raise typer.Exit(1) from exc
    try:
        result = client.ask(text, model=model, grounding=not no_grounding, timeout=timeout)
    except client.GoogleError as exc:
        _fail(exc)
    if json_out:
        _json_out(result)
        return
    ch.console.print(result["answer"])
    sources = result.get("sources") or []
    if sources:
        ch.dim(f"{len(sources)} source(s) · {result.get('model')} · {result.get('elapsed_s')}s")
        for source in sources[:8]:
            ch.dim(f"  {source['title']} — {source['uri']}")
    else:
        ch.warning("no grounding sources returned (grounding off, or Google cited none)")


@app.command("status")
def status(
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Is a Google API key configured, and which model/endpoint is used?"""
    data = client.status()
    if json_out:
        _json_out(data)
        raise typer.Exit(0 if data["ok"] else 1)
    if data["ok"]:
        ch.success(f"Google AI ready — key {data['key']}, model {data['model']}")
        ch.dim("grounding with Google Search: on · billed per request by Google")
    else:
        ch.warning("no Google API key configured")
        ch.dim("create one at https://aistudio.google.com/apikey, then:")
        ch.dim("  set GEMINI_API_KEY in the environment, or `navig config set google.api_key <key>`")
        raise typer.Exit(1)
