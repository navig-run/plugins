"""navig-google — AI answers grounded in Google Search, the sanctioned way.

Google does not expose its AI Overviews as an API, and scraping them breaks Google's terms and gets
accounts blocked. The supported route is the Gemini API's **grounding with Google Search**: the model
may run Google searches and must return the sources it used (``groundingMetadata``), so you get an
AI answer *and* verifiable citations — billed per request, with a key you control.

This module is the transport: key resolution, request shape, response parsing and error masking (the
key never appears in an error message or a log line).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
KEY_VARS = ("NAVIG_GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")
CONFIG_KEY = "google.api_key"


class GoogleError(RuntimeError):
    """The request could not be made or the response could not be used."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


def masked(key: str) -> str:
    """A key safe to print: first four and last four characters only."""
    if not key:
        return "(none)"
    if len(key) <= 12:
        return "****"
    return f"{key[:4]}…{key[-4:]}"


def api_key() -> str:
    """Resolve the key: env first, then NAVIG's config (`google.api_key`), then the vault."""
    for name in KEY_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return _config_key() or _vault_key()


def _vault_key() -> str:
    """The Google AI key kept in the shared NAVIG vault, under either name it is stored as."""
    from navig_sdk import keys  # noqa: PLC0415

    return next((k for name in ("google_ai", "google") if (k := keys.api_key(name, caller="navig-google"))), "")


def _config_key() -> str:
    try:
        result = subprocess.run(  # noqa: S603 - the navig CLI on PATH, no shell
            ["navig", "config", "get", CONFIG_KEY],
            capture_output=True, text=True, timeout=4, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    output = (result.stdout or "").strip()
    # `navig config get` may decorate the value; take the last non-empty line without spaces.
    for line in reversed(output.splitlines()):
        line = line.strip()
        if line and " " not in line and not line.startswith(("⚠", "Key", "•")):
            return line
    return ""


def build_body(query: str, *, grounding: bool = True) -> dict[str, Any]:
    """The generateContent body: the question, and (by default) Google Search grounding."""
    body: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": str(query).strip()}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 2048},
    }
    if grounding:
        body["tools"] = [{"google_search": {}}]
    return body


def _answer_text(payload: dict[str, Any]) -> str:
    candidates = payload.get("candidates") or []
    if not candidates:
        return ""
    parts = ((candidates[0] or {}).get("content") or {}).get("parts") or []
    return "\n".join(str(part.get("text") or "") for part in parts if isinstance(part, dict)).strip()


def _sources(payload: dict[str, Any]) -> list[dict[str, str]]:
    metadata = ((payload.get("candidates") or [{}])[0] or {}).get("groundingMetadata") or {}
    sources: list[dict[str, str]] = []
    seen: set[str] = set()
    for chunk in metadata.get("groundingChunks") or []:
        web = (chunk or {}).get("web") or {}
        uri = str(web.get("uri") or "").strip()
        title = str(web.get("title") or uri).strip()
        if uri and uri not in seen:
            seen.add(uri)
            sources.append({"title": title, "uri": uri})
    return sources


def parse_response(payload: dict[str, Any]) -> dict[str, Any]:
    """Answer, cited sources and usage from a generateContent response."""
    usage = payload.get("usageMetadata") or {}
    return {
        "answer": _answer_text(payload),
        "sources": _sources(payload),
        "usage": {
            "prompt_tokens": int(usage.get("promptTokenCount") or 0),
            "candidates_tokens": int(usage.get("candidatesTokenCount") or 0),
            "total_tokens": int(usage.get("totalTokenCount") or 0),
        },
    }


def _http_post(url: str, body: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed HTTPS host
        return json.loads(response.read().decode("utf-8", "replace"))


def ask(
    query: str,
    *,
    model: str = DEFAULT_MODEL,
    grounding: bool = True,
    timeout: float = 60.0,
    retries: int = 1,
) -> dict[str, Any]:
    """One grounded question. Refuses without a key; never prints or returns the key."""
    query = " ".join(str(query or "").split())
    if not query:
        raise GoogleError("nothing to ask: pass a question")
    key = api_key()
    if not key:
        raise GoogleError(
            "no Google API key configured",
            "set GEMINI_API_KEY (or NAVIG_GOOGLE_API_KEY), or `navig config set google.api_key <key>` "
            "— create one at https://aistudio.google.com/apikey",
        )
    url = ENDPOINT.format(model=urllib.parse.quote(model, safe="")) + "?key=" + urllib.parse.quote(key)
    body = build_body(query, grounding=grounding)
    started = time.monotonic()
    last_error = ""
    for attempt in range(retries + 1):
        try:
            payload = _http_post(url, body, timeout=timeout)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except (OSError, ValueError):
                detail = ""
            detail = re.sub(r"key=[^&\"\\s]+", "key=***", detail)
            last_error = f"HTTP {exc.code}: {detail}"
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            if exc.code == 401:
                raise GoogleError(f"Google rejected the API key ({masked(key)})",
                                  "check the key in NAVIG config or GEMINI_API_KEY") from None
            raise GoogleError(f"Google API error — {last_error}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise GoogleError(f"could not reach the Gemini API: {str(exc)[:160]}") from None
        parsed = parse_response(payload)
        if not parsed["answer"]:
            raise GoogleError("Google returned no answer (possibly blocked or empty prompt)")
        parsed.update({"ok": True, "model": model, "grounded": bool(grounding),
                       "elapsed_s": round(time.monotonic() - started, 1)})
        return parsed
    raise GoogleError(f"Google API error — {last_error}")


def status() -> dict[str, Any]:
    """Whether a key is configured, without revealing it."""
    key = api_key()
    return {"ok": bool(key), "key": masked(key), "model": DEFAULT_MODEL,
            "endpoint": ENDPOINT.format(model=DEFAULT_MODEL),
            "grounding": True}
