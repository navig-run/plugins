"""Fill a resolved one-time code into the page — verify, submit, confirm.

The email half hands over a code and a flow. This module owns the last metre: find the
field, set the value so React/Vue see it (native prototype setter + bubbling events,
the technique :mod:`navig_browser.autofill` already uses), **read it back** and refuse
to submit unless every cell holds what was written, click the button, and decide
whether the page actually moved on.

Read-back is the difference between "we typed it" and "it took": a hostile or
framework-controlled widget can swallow programmatic input, and a silent wrong fill
burns one of the service's attempts. A failed read-back is reported, never retried
blindly.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger("navig_browser.otp")

#: Inputs a one-time-code step is built from. Same list the autofill filler uses.
SELECTORS = (
    "input[autocomplete='one-time-code'], input[name*='otp' i], input[id*='otp' i], "
    "input[name*='code' i], input[id*='code' i], input[name*='token' i], "
    "input[name*='2fa' i], input[id*='2fa' i], input[name*='verif' i]"
)

def _page_mismatch(url: str, target_domain: str) -> str:
    """Why this page may not receive a code for *target_domain* ("" when it may)."""
    from navig_email.otp.gates import registrable_domain  # noqa: PLC0415 — the registry's owner

    host = urlsplit(str(url or "")).hostname or ""
    if host and registrable_domain(host) == registrable_domain(target_domain):
        return ""
    return f"the page ({host or 'unknown'}) is not the flow's target ({target_domain})"


_READBACK_JS = r"""
(code) => {
  const vis = (el) => el && el.offsetParent !== null && !el.disabled && el.type !== 'hidden';
  const pick = (sel) => Array.from(document.querySelectorAll(sel)).filter((i) => vis(i) && i.type !== 'password');
  let fields = pick("input[autocomplete='one-time-code'], input[name*='otp' i], input[id*='otp' i], " +
    "input[name*='code' i], input[id*='code' i], input[name*='token' i], " +
    "input[name*='2fa' i], input[id*='2fa' i], input[name*='verif' i]");
  if (fields.length !== 1) {
    const boxes = Array.from(document.querySelectorAll("input[maxlength='1']")).filter(vis);
    if (boxes.length >= 2 && boxes.length <= 8) fields = boxes;
  }
  const values = fields.map((f) => String(f.value));
  const joined = values.join("");
  return {
    count: fields.length,
    values: values,
    joined: joined,
    matches: joined === String(code),
    complete: values.length > 0 && values.every((v) => v.length > 0),
    prefixes: values.map((v) => v.slice(0, 2)),
  };
}
"""

_NO_OTP_JS = r"""
() => {
  const vis = (el) => el && el.offsetParent !== null && !el.disabled && el.type !== 'hidden';
  const inputs = Array.from(document.querySelectorAll(
    "input[autocomplete='one-time-code'], input[name*='otp' i], input[id*='otp' i], " +
    "input[name*='code' i], input[id*='code' i], input[name*='token' i], " +
    "input[name*='2fa' i], input[id*='2fa' i], input[name*='verif' i]"))
    .filter((i) => vis(i) && i.type !== 'password');
  const boxes = Array.from(document.querySelectorAll("input[maxlength='1']")).filter(vis);
  return inputs.length === 0 && boxes.length === 0;
}
"""

_OTP_PRESENT_JS = r"""
() => {
  const vis = (el) => el && el.offsetParent !== null && !el.disabled && el.type !== 'hidden';
  const inputs = Array.from(document.querySelectorAll(
    "input[autocomplete='one-time-code'], input[name*='otp' i], input[id*='otp' i], " +
    "input[name*='code' i], input[id*='code' i], input[name*='token' i], " +
    "input[name*='2fa' i], input[id*='2fa' i], input[name*='verif' i]"))
    .filter((i) => vis(i) && i.type !== 'password');
  const boxes = Array.from(document.querySelectorAll("input[maxlength='1']")).filter(vis);
  return { found: inputs.length > 0 || boxes.length >= 2, single: inputs.length === 1, boxes: boxes.length };
}
"""


@dataclass
class FillResult:
    """What the fill step did — every field is evidence the caller can log."""

    success: bool = False
    found: bool = False
    filled: bool = False
    verified: bool = False
    submitted: bool = False
    moved_on: bool = False
    fields: int = 0
    url_before: str = ""
    url_after: str = ""
    error: str = ""

    def to_public(self) -> dict[str, Any]:
        return asdict(self)


async def detect(controller: Any) -> dict[str, Any]:
    """Whether the current page shows a one-time-code step."""
    try:
        return dict(await controller._page.evaluate(_OTP_PRESENT_JS))  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001 — a page that dies mid-check is "not found"
        logger.debug("[otp] field detection failed: {}", exc)
        return {"found": False, "single": False, "boxes": 0}


async def fill_code(
    controller: Any,
    code: str,
    *,
    submit: bool = True,
    settle_ms: int = 400,
) -> FillResult:
    """Type *code*, verify every field, submit, and report whether the page moved on."""
    result = FillResult()
    if not str(code or "").strip():
        result.error = "empty code"
        return result
    try:
        result.url_before = await controller.get_url()
    except Exception:  # noqa: BLE001
        result.url_before = ""

    from navig_browser.autofill import _OTP_FILL_JS  # noqa: PLC0415

    try:
        filled = dict(await controller._page.evaluate(_OTP_FILL_JS, str(code)))  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        result.error = f"fill failed: {type(exc).__name__}"
        return result
    result.found = bool(filled.get("found"))
    result.filled = bool(filled.get("filled"))
    if not result.found:
        result.error = "no one-time-code field on the page"
        return result
    if not result.filled:
        result.error = "the field did not accept the code"
        return result

    try:
        readback = dict(await controller._page.evaluate(_READBACK_JS, str(code)))  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        result.error = f"read-back failed: {type(exc).__name__}"
        return result
    result.fields = int(readback.get("count") or 0)
    result.verified = bool(readback.get("matches"))
    if not result.verified:
        result.error = "a field rejected or rewrote the code"
        return result

    if submit:
        try:
            if filled.get("hasSubmit"):
                await controller._page.click("[data-navig-otp-submit='1'], [data-navig-submit='1']")  # noqa: SLF001
            else:
                await controller._page.keyboard.press("Enter")  # noqa: SLF001
            result.submitted = True
        except Exception as exc:  # noqa: BLE001
            result.error = f"submit failed: {type(exc).__name__}"
            return result
        try:
            await controller.wait_for_stable()
        except Exception:  # noqa: BLE001 — a slow page is not a failed fill
            pass
        if settle_ms:
            import asyncio

            await asyncio.sleep(settle_ms / 1000)

    try:
        result.url_after = await controller.get_url()
    except Exception:  # noqa: BLE001
        result.url_after = ""
    try:
        result.moved_on = bool(await controller._page.evaluate(_NO_OTP_JS))  # noqa: SLF001
    except Exception:  # noqa: BLE001
        result.moved_on = False
    result.success = result.verified and (result.moved_on or (result.url_after and result.url_after != result.url_before))
    if not result.success and not result.error:
        result.error = "the page did not accept the code"
    return result


async def fill_for_flow(
    controller: Any,
    registry: Any,
    flow_id: str,
    *,
    submit: bool | None = None,
    sender_domain: str = "",
) -> FillResult:
    """Take the flow's code (purging it), fill the page, and record the outcome.

    The page is checked first, so a wrong page never sees the code and never consumes it.
    ``submit=None`` follows the gate; an explicit value is the operator's own choice.
    """
    flow = registry.flow(flow_id)
    if flow is None:
        return FillResult(error="unknown flow")
    if flow.status == "dropped":
        return FillResult(error="this flow was discarded")
    try:
        url = await controller.get_url()
    except Exception:  # noqa: BLE001 — an unknown page is not the target page
        url = ""
    mismatch = _page_mismatch(url, flow.target_domain)
    if mismatch:
        return FillResult(url_before=url, error=mismatch)
    code = registry.take_code(flow_id)
    if code is None:
        return FillResult(error="no code is held for this flow")
    do_submit = flow.submit if submit is None else submit
    result = await fill_code(controller, code.value, submit=do_submit)
    if not do_submit and result.verified:
        result.success, result.error = True, ""
        registry.mark_used(flow_id, sender_domain=sender_domain)
        registry.record_outcome(
            flow_id,
            "ready",
            reason="code entered, not submitted",
            masked=code.masked,
            sender_domain=sender_domain,
            decision=flow.decision or "present",
        )
        return result
    if result.success:
        registry.mark_used(flow_id, sender_domain=sender_domain)
        registry.record_outcome(
            flow_id,
            "filled",
            reason="code entered and the page moved on",
            masked=code.masked,
            sender_domain=sender_domain,
            decision="autofill",
        )
    else:
        registry.record_outcome(
            flow_id,
            "failed",
            reason=result.error or "the fill was not confirmed",
            masked=code.masked,
            sender_domain=sender_domain,
            decision="autofill",
        )
    return result
