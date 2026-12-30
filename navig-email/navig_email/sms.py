"""Instant SMS relay for one-time codes.

An SMS is what makes a code *enterable* without copying it: iOS and Android read the code
out of a text message and offer it above the keyboard. The relay forwards the provider's own
code — it never mints one, never extends a deadline and never retries a rejected code, so
the provider's expiry and single-use rules still decide everything.

Credentials are ordinary vault providers, so nothing here reads the environment:

===============  ==========================================================
provider         meaning
===============  ==========================================================
``twilio_account_sid``            ``AC…`` account
``twilio_auth_token``             account auth token
``twilio_messaging_service_sid``  optional ``MG…`` sender pool
``twilio_sms_from``               optional verified sender when no pool is set
``my_phone_number``               the operator's mobile, E.164
===============  ==========================================================

A French mobile is usually written ``+33 06 …`` — the leading zero after the country code is
a national convention and is not dialable, so :func:`e164` drops it.

Never logs or returns a token: :func:`describe` reports only which piece is missing.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

PROVIDERS = {
    "sid": "twilio_account_sid",
    "token": "twilio_auth_token",
    "messaging_service": "twilio_messaging_service_sid",
    "sender": "twilio_sms_from",
    "to": "my_phone_number",
}

API = "https://api.twilio.com"
TIMEOUT = 20
MAX_BODY = 300


def _value(provider: str) -> str:
    """The plain value of a vault provider (``""`` when absent or unlocked)."""
    try:
        from navig_vault.core import get_vault

        credential = get_vault().get(provider, caller="navig-email.sms")
    except Exception:  # noqa: BLE001 — no vault / locked vault = no SMS
        return ""
    data = getattr(credential, "data", None) or {}
    return str(data.get("value") or "").strip()


def e164(value: str) -> str:
    """A dialable number from a human one (``+3306 98 99 96 6`` → ``+33698989666``)."""
    digits = re.sub(r"\D", "", value or "")
    if not digits:
        return ""
    if digits.startswith("33") and digits[2:3] == "0":
        digits = "33" + digits[3:]
    elif digits.startswith("0033"):
        digits = digits[2:]
    return "+" + digits


def describe() -> dict[str, Any]:
    """What is configured — never the values themselves."""
    sid = _value(PROVIDERS["sid"])
    token = _value(PROVIDERS["token"])
    to = e164(_value(PROVIDERS["to"]))
    pool = _value(PROVIDERS["messaging_service"])
    sender = _value(PROVIDERS["sender"])
    missing = []
    if not sid:
        missing.append(PROVIDERS["sid"])
    if not token:
        missing.append(PROVIDERS["token"])
    if not to:
        missing.append(PROVIDERS["to"])
    if not pool and not sender and not _pool_capable():
        missing.append(f"{PROVIDERS['messaging_service']} or {PROVIDERS['sender']}")
    return {
        "configured": not missing,
        "account": sid[:6] + "…" if sid else "",
        "to": to[:4] + "…" + to[-2:] if len(to) > 6 else to,
        "messaging_service": pool[:6] + "…" if pool else "",
        "sender": sender,
        "missing": missing,
    }


def _pool_capable() -> bool:
    """A stale Messaging Service SID is harmless: Twilio falls back to the number pool."""
    return bool(_value(PROVIDERS["messaging_service"]))


def configured() -> bool:
    return bool(describe()["configured"])


def _auth(sid: str, token: str) -> str:
    return base64.b64encode(f"{sid}:{token}".encode()).decode()


def _post(path: str, form: dict[str, str], sid: str, token: str) -> tuple[bool, str]:
    body = urllib.parse.urlencode(form).encode()
    request = urllib.request.Request(
        API + path,
        data=body,
        method="POST",
        headers={
            "Authorization": "Basic " + _auth(sid, token),
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "ignore")
            parsed = json.loads(detail)
            detail = f"{parsed.get('code')} {parsed.get('message')}"
        except Exception:  # noqa: BLE001 — an unparseable body is still reported
            detail = detail[:200] or str(exc)
        return False, detail.strip()
    except Exception as exc:  # noqa: BLE001 — network failure, never fatal to a watch pass
        return False, f"{type(exc).__name__}: {exc}"[:200]
    status = payload.get("status") or "accepted"
    return True, f"{status} · {payload.get('sid', '')[:12]}"


def body_for(code: str, *, site: str = "", sender: str = "") -> str:
    """The text itself: the code first, so it is the first thing a parser (or a human) sees."""
    where = (site or sender or "NAVIG").strip()
    text = f"{code} — {where} verification code"
    return text[:MAX_BODY]


def send_code(
    code: str,
    *,
    site: str = "",
    sender: str = "",
    to: str = "",
) -> tuple[bool, str]:
    """Send one code by SMS. Returns ``(sent, detail)`` and never raises."""
    code = (code or "").strip()
    if not code:
        return False, "no code to send"
    sid = _value(PROVIDERS["sid"])
    token = _value(PROVIDERS["token"])
    target = e164(to) or e164(_value(PROVIDERS["to"]))
    if not (sid and token and target):
        return False, f"not configured ({', '.join(describe()['missing']) or 'unknown'})"
    form = {"To": target, "Body": body_for(code, site=site, sender=sender)}
    pool = _value(PROVIDERS["messaging_service"])
    sender_number = _value(PROVIDERS["sender"])
    if pool:
        form["MessagingServiceSid"] = pool
    elif sender_number:
        form["From"] = sender_number
    ok, detail = _post(f"/2010-04-01/Accounts/{sid}/Messages.json", form, sid, token)
    if not ok and pool:
        # A dead service SID must not cost the operator the code: retry through the number.
        retry = {"To": target, "Body": form["Body"]}
        if sender_number:
            retry["From"] = sender_number
        ok, detail2 = _post(
            f"/2010-04-01/Accounts/{sid}/Messages.json", retry, sid, token
        ) if sender_number else (False, detail)
        if ok:
            return ok, detail2
    return ok, detail


def test(*, to: str = "") -> tuple[bool, str]:
    """Prove the pipeline end to end with an obviously fake code."""
    return send_code("884422", site="NAVIG relay test", to=to)
