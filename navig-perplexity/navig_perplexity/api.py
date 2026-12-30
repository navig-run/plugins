"""The official Perplexity API as a second transport.

The CDP backend drives the operator's desktop window; this one talks to
``https://api.perplexity.ai`` with a key. Same task, same result shape, different transport:

* **What the API can do** — ask a question, get prose plus citations, choose one of the documented
  Sonar models. That is it.
* **What it cannot do** — there is no model *picker* to discover (the model list is the documented
  contract, overridable in config and clearly labelled as such), no conversations server-side
  (continuation replays the transcript NAVIG stores), no connectors, no modes, no file uploads.
  Those requests are refused by name, never silently ignored.

The client itself is NAVIG's existing provider (``navig.providers.perplexity``), so this file only
adapts it to the plugin's result contract.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Callable

#: The documented Sonar family (api.perplexity.ai). Not discovered — the API has no catalogue
#: endpoint — so it is labelled ``documented`` in results and overridable via settings.
DOCUMENTED_MODELS: list[dict[str, Any]] = [
    {"label": "sonar", "detail": "fast web search + synthesis", "gated": False},
    {"label": "sonar-pro", "detail": "deeper search, more citations", "gated": False},
    {"label": "sonar-reasoning", "detail": "search with a reasoning pass", "gated": False},
    {"label": "sonar-reasoning-pro", "detail": "reasoning + deeper search", "gated": False},
    {"label": "sonar-deep-research", "detail": "long research report", "gated": False},
]

#: Environment variables the key may arrive through, in order.
_KEY_ENVS = ("PERPLEXITY_API_KEY", "PPLX_API_KEY", "NAVIG_PERPLEXITY_API_KEY")


class ApiError(RuntimeError):
    """An API call that failed, with the reason and a next step."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


def api_key() -> str:
    """The operator's key: environment first, then NAVIG settings. Never printed."""
    for name in _KEY_ENVS:
        value = os.environ.get(name)
        if value:
            return str(value).strip()
    try:
        from navig_sdk import settings  # noqa: PLC0415 - standalone has no navig
    except ImportError:
        return ""
    value = settings.get("perplexity", "api_key", "")
    return str(value or "").strip()


def available() -> bool:
    return bool(api_key())


def models() -> dict[str, Any]:
    """The model list this backend offers, plus why it is a documented list, not a discovery."""
    configured = []
    try:
        from navig_sdk import settings  # noqa: PLC0415

        configured = list(settings.get("perplexity", "api_models", []) or [])
    except ImportError:
        configured = []
    rows = [dict(row) for row in DOCUMENTED_MODELS]
    for label in configured:
        label = str(label).strip()
        if label and not any(row["label"] == label for row in rows):
            rows.append({"label": label, "detail": "configured model", "gated": False})
    return {
        "ok": True,
        "source": "documented",
        "current": rows[0]["label"] if rows else "",
        "models": rows,
        "gated": [],
        "capabilities": [
            {
                "label": row["label"],
                "family": "sonar",
                "gated": False,
                "thinking": "reasoning" in row["label"],
                "auto_router": False,
                "traits": {
                    "speed": 3 if row["label"] == "sonar" else 2,
                    "writing": 2,
                    "reasoning": 3 if "reasoning" in row["label"] else 1,
                    "research": 3 if "deep-research" in row["label"] else 2,
                },
                "notes": "documented API model (not discovered from the app)",
            }
            for row in rows
        ],
    }


class ApiBackend:
    """One ask over the API. Stateless: the caller replays the stored transcript."""

    name = "api"

    def __init__(
        self,
        *,
        key: str | None = None,
        timeout: float = 180.0,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.key = key if key is not None else api_key()
        self.timeout = timeout
        self._factory = client_factory

    # ── capability contract (what the engine may ask this backend) ─────

    @property
    def supports(self) -> dict[str, bool]:
        return {
            "threads": False,      # no server-side conversation; NAVIG replays its transcript
            "modes": False,
            "connectors": False,
            "attachments": False,
            "screenshots": False,
            "models_discovered": False,
        }

    def require(self, *, mode: str, connectors: list[str], attachments: list[str]) -> None:
        """Refuse, by name, anything this transport cannot do."""
        if mode and mode != "auto" and mode != "search":
            raise ApiError(
                f"mode {mode!r} is desktop-only (the API has no modes)",
                "drop --mode, or run against the desktop app (backend=cdp)",
            )
        if connectors:
            raise ApiError(
                "connectors are desktop-only (the API has no connector surface)",
                "drop --connector, or run against the desktop app (backend=cdp)",
            )
        if attachments:
            raise ApiError(
                "file attachments are desktop-only (the API takes text, and images only on "
                "vision models this plugin does not claim to support)",
                "drop --attach, or run against the desktop app (backend=cdp)",
            )

    # ── the call ───────────────────────────────────────────────────────

    def ask(
        self,
        prompt: str,
        *,
        model: str = "sonar",
        history: list[dict[str, str]] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if not self.key:
            raise ApiError(
                "no Perplexity API key is configured",
                "set PERPLEXITY_API_KEY (or plugins.perplexity.api_key) to use backend=api",
            )
        started = time.monotonic()
        client = self._make_client()
        messages = list(history or [])
        messages.append({"role": "user", "content": prompt})
        try:
            result = self._run(client, messages, model, timeout or self.timeout)
        except ApiError:
            raise
        except Exception as exc:  # noqa: BLE001 - provider errors become one honest message
            raise ApiError(f"the Perplexity API call failed: {exc}",
                           "check the key, the model name and network access") from exc
        finally:
            self._close(client)

        answer = str(getattr(result, "content", "") or "")
        sources = [str(url) for url in (getattr(result, "citations", None) or [])]
        used = str(getattr(result, "model", "") or model)
        usage = getattr(result, "usage", None) or {}
        return {
            "ok": bool(answer),
            "answer": answer,
            "sources": sources,
            "model": used,
            "thread": "",
            "elapsed_s": round(time.monotonic() - started, 2),
            "usage": usage if isinstance(usage, dict) else {},
            "warnings": [] if answer else ["the API returned no content"],
        }

    # ── plumbing ───────────────────────────────────────────────────────

    def _make_client(self) -> Any:
        if self._factory is not None:
            return self._factory(api_key=self.key)
        from navig.providers.perplexity import create_perplexity_client  # noqa: PLC0415

        return create_perplexity_client(api_key=self.key)

    def _run(self, client: Any, messages: list[dict[str, str]], model: str,
             timeout: float) -> Any:
        """Run the provider's async ``search`` (or ``complete``) to completion."""
        prompt = "\n\n".join(message["content"] for message in messages
                             if message.get("role") == "user")
        if hasattr(client, "search"):
            return asyncio.run(client.search(prompt, model=model, max_tokens=2048))
        from navig.providers.clients import CompletionRequest  # noqa: PLC0415

        request = CompletionRequest(messages=messages, model=model, max_tokens=2048)
        return asyncio.run(client.complete(request))

    @staticmethod
    def _close(client: Any) -> None:
        try:
            closer = getattr(client, "close", None)
            if closer is None:
                return
            outcome = closer()
            if asyncio.iscoroutine(outcome):
                asyncio.run(outcome)
        except Exception:  # noqa: BLE001 - closing a failed client is best effort
            pass


def history_path() -> Path:
    """Where a transcript is stored when it has to be replayed (API is stateless)."""
    try:
        from navig_sdk.host import data_dir  # noqa: PLC0415
    except ImportError:
        base = Path(os.environ.get("NAVIG_DATA_DIR") or (Path.home() / ".navig" / "data"))
    else:
        base = data_dir()
    return Path(base) / "perplexity" / "history"


def load_history(alias: str) -> list[dict[str, str]]:
    path = history_path() / f"{alias}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [item for item in data if isinstance(item, dict)][:40]


def append_history(alias: str, prompt: str, answer: str, *, limit: int = 12) -> None:
    """Keep a bounded transcript so the next API turn can continue the conversation."""
    path = history_path()
    path.mkdir(parents=True, exist_ok=True)
    messages = load_history(alias)
    messages += [{"role": "user", "content": prompt},
                 {"role": "assistant", "content": answer[:6000]}]
    messages = messages[-2 * limit:]
    (path / f"{alias}.json").write_text(json.dumps(messages, ensure_ascii=False), encoding="utf-8")
