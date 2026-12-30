"""The Comet sidebar assistant: ask about whatever page the operator is looking at.

Comet (Perplexity's Chromium browser) ships a Copilot-style sidebar — a Perplexity assistant that
sees the **current tab**, so a question like "summarise this page" is answered with that page's
context. The sidebar is a real page target (`/sidecar?copilot=true`) with the same composer markup
as the app (`#ask-input`, `[data-renderer="lm"]` prose blocks), so it can be driven over CDP.

This module is the thin, testable layer: find the browser, pick the sidebar target, optionally
activate the tab the question is about, send the prompt and read the answer back.
"""

from __future__ import annotations

import time
from typing import Any

SIDECAR_URL = "https://www.perplexity.ai/sidecar?copilot=true"
DEFAULT_PORTS: tuple[int, ...] = (9224, 9222, 9223, 9225, 9226)
CHROME_MARKER = "chrome/"

#: The assistant's own chrome (mode chips, buttons) is not the answer.
PROSE_CLASS = "prose"

READ_ANSWER = r"""
() => {
  const blocks = [...document.querySelectorAll('[data-renderer="lm"]')];
  const prose = blocks.filter((el) => (el.className || '').split(/\s+/).includes('prose'));
  const last = prose[prose.length - 1] || null;
  const citations = [...document.querySelectorAll('a[href^="http"]')]
    .map((a) => a.getAttribute('href') || '')
    .filter((href) => href && !href.includes('perplexity.ai/search/'));
  return {
    answer: last ? (last.innerText || '').trim() : '',
    blocks: blocks.length,
    citations: [...new Set(citations)].slice(0, 12),
    body: (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').slice(0, 400),
  };
}
"""

SEND = r"""
(question) => {
  const input = document.querySelector('#ask-input');
  if (!input) return {ok: false, error: 'the sidebar has no composer (#ask-input)'};
  input.focus();
  return {ok: true, current: (input.innerText || '').trim()};
}
"""


def answer_from_payload(payload: dict[str, Any]) -> str:
    """The answer text out of a ``READ_ANSWER`` payload."""
    return str(payload.get("answer") or "").strip()


def sources_from_payload(payload: dict[str, Any]) -> list[str]:
    return [str(url) for url in payload.get("citations") or [] if str(url).startswith("http")]


def pick_page(urls: list[str], needle: str) -> int | None:
    """The index of the first target whose URL contains ``needle`` (case-insensitive)."""
    wanted = str(needle or "").strip().lower()
    if not wanted:
        return None
    for index, url in enumerate(urls):
        if wanted in str(url).lower():
            return index
    return None


def find_comet_port(ports: tuple[int, ...] = DEFAULT_PORTS) -> int | None:
    """The first port that answers as a Chromium browser (Comet's CDP endpoint)."""
    import urllib.error
    import urllib.request

    for port in ports:
        try:
            with urllib.request.urlopen(  # noqa: S310 - loopback only
                f"http://127.0.0.1:{port}/json/version", timeout=0.6
            ) as response:
                import json

                info = json.loads(response.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, OSError, ValueError):
            continue
        agent = str(info.get("User-Agent", "")).lower()
        if CHROME_MARKER in agent:
            return port
    return None


def ask(
    question: str,
    *,
    port: int | None = None,
    page: str = "",
    timeout: float = 180.0,
    poll_s: float = 1.0,
) -> dict[str, Any]:
    """Ask the sidebar; with ``page`` given, activate the tab the question is about first."""
    from playwright.sync_api import sync_playwright  # noqa: PLC0415 - optional transport

    port = port or find_comet_port()
    if not port:
        return {
            "ok": False,
            "error": "Comet is not exposing a debug port",
            "hint": "start Comet once with --remote-debugging-port=9224 "
                    "(or install/launch it with `winget install Perplexity.Comet`)",
        }
    started = time.monotonic()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            pages = list(context.pages)
            sidecar = next((pg for pg in pages if "sidecar" in pg.url), None)
            if sidecar is None:
                sidecar = context.new_page()
                sidecar.goto(SIDECAR_URL, wait_until="domcontentloaded", timeout=30000)
                time.sleep(2.0)
            if page:
                urls = [pg.url for pg in pages]
                index = pick_page(urls, page)
                if index is not None:
                    pages[index].bring_to_front()
                elif "://" in page:
                    target = context.new_page()
                    target.goto(page, wait_until="domcontentloaded", timeout=30000)
                    target.bring_to_front()
                else:
                    return {
                        "ok": False,
                        "error": f"no open tab matches {page!r}",
                        "hint": "pass a full URL to open a new tab, or one of the open tab URLs",
                        "tabs": [url for url in urls if url.startswith("http")][:10],
                    }
                time.sleep(1.0)
            sent = sidecar.evaluate(SEND, question)
            if not sent.get("ok"):
                return {"ok": False, "error": sent.get("error") or "could not focus the composer"}
            sidecar.keyboard.insert_text(question)
            time.sleep(0.6)
            sidecar.keyboard.press("Enter")
            answer = ""
            payload: dict[str, Any] = {}
            deadline = started + timeout
            while time.monotonic() < deadline:
                time.sleep(poll_s)
                payload = sidecar.evaluate(READ_ANSWER)
                candidate = answer_from_payload(payload)
                if candidate and len(candidate) > 8:
                    time.sleep(1.5)  # let the stream finish
                    payload = sidecar.evaluate(READ_ANSWER)
                    answer = answer_from_payload(payload)
                    break
            elapsed = round(time.monotonic() - started, 1)
            if not answer:
                return {
                    "ok": False,
                    "error": f"no answer appeared within {timeout:.0f}s",
                    "elapsed_s": elapsed,
                    "page": str(sidecar.url),
                }
            return {
                "ok": True,
                "answer": answer,
                "sources": sources_from_payload(payload),
                "elapsed_s": elapsed,
                "page": str(sidecar.url),
            }
    except Exception as exc:  # noqa: BLE001 - the CLI turns this into one actionable line
        return {"ok": False, "error": str(exc).splitlines()[0][:200]}
