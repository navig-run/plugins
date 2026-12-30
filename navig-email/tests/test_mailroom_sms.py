"""The SMS relay: a resolved code becomes a text the phone can fill itself.

What these pin, and why each one matters:

* the number is dialable — a French mobile is written ``+33 06 …`` and Twilio accepts the
  message while silently normalising the recipient, so a wrong ``e164`` looks like success;
* nothing secret leaks — ``describe`` is printed in the CLI and pasted into replies;
* a dead Messaging Service SID never costs the code — Twilio answers 404 for a pool that no
  longer exists while the number pool would still deliver.

No network: ``_post`` is replaced, and the vault is a fake, so these run offline.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig_email import sms, watch


class _Credential:
    def __init__(self, data: dict) -> None:
        self.data = dict(data)


class FakeVault:
    """The slice of navig-vault ``sms._value`` uses."""

    def __init__(self, values: dict[str, str]) -> None:
        self.values = dict(values)

    def get(self, provider: str, caller: str = "unknown"):  # noqa: ANN001, ANN201
        value = self.values.get(provider)
        return None if value is None else _Credential({"value": value})


def _install(monkeypatch: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    import navig_vault.core as core

    monkeypatch.setattr(core, "get_vault", lambda: FakeVault(values))


FULL = {
    "twilio_account_sid": "AC" + "0" * 32,
    "twilio_auth_token": "t" * 32,
    "twilio_messaging_service_sid": "MG" + "1" * 32,
    "my_phone_number": "+33 06 98 99 99 66",
}


def test_e164_drops_the_national_zero() -> None:
    assert sms.e164("+33 06 98 99 99 66") == "+33698999966"
    assert sms.e164("0033 6 98 99 99 66") == "+33698999966"
    assert sms.e164("+1 (783) 326-77") == "+178332677"
    assert sms.e164("") == ""
    assert sms.e164("not a number") == ""


def test_body_leads_with_the_code() -> None:
    body = sms.body_for("112312", site="cloudflare.com")
    assert body.startswith("112312")
    assert "cloudflare.com" in body
    assert sms.body_for("9" * 400)[:3] == "999"
    assert len(sms.body_for("9" * 400)) <= sms.MAX_BODY


def test_describe_reports_readiness_without_leaking_values(monkeypatch) -> None:
    _install(monkeypatch, FULL)

    info = sms.describe()

    assert info["configured"] is True
    assert info["missing"] == []
    assert info["account"].startswith("AC")
    assert "…" in info["account"]
    assert info["to"].startswith("+336")
    assert info["to"].endswith("66")
    assert "98999966" not in str(info)
    assert info["messaging_service"].startswith("MG")


def test_describe_names_the_missing_piece(monkeypatch) -> None:
    values = dict(FULL)
    values.pop("twilio_auth_token")
    _install(monkeypatch, values)

    info = sms.describe()

    assert info["configured"] is False
    assert "twilio_auth_token" in info["missing"]


def test_no_vault_means_not_configured(monkeypatch) -> None:
    import navig_vault.core as core

    def boom() -> None:
        raise RuntimeError("locked")

    monkeypatch.setattr(core, "get_vault", boom)

    assert sms.configured() is False
    assert sms.send_code("123456")[0] is False


def test_send_uses_the_pool_and_a_dialable_number(monkeypatch) -> None:
    _install(monkeypatch, FULL)
    seen: list[dict[str, str]] = []

    def fake_post(path, form, sid, token):  # noqa: ANN001, ANN202
        seen.append({"path": path, **form})
        return True, "accepted · SM123"

    monkeypatch.setattr(sms, "_post", fake_post)

    ok, detail = sms.send_code("112312", site="cloudflare.com")

    assert ok is True
    assert detail == "accepted · SM123"
    assert seen[0]["To"] == "+33698999966"
    assert seen[0]["MessagingServiceSid"] == FULL["twilio_messaging_service_sid"]
    assert seen[0]["Body"].startswith("112312")
    assert seen[0]["path"].endswith("/Messages.json")


def test_a_dead_pool_falls_back_to_the_sender_number(monkeypatch) -> None:
    values = dict(FULL)
    values["twilio_sms_from"] = "+16599033327"
    _install(monkeypatch, values)
    calls: list[dict[str, str]] = []

    def fake_post(path, form, sid, token):  # noqa: ANN001, ANN202
        calls.append(dict(form))
        return (False, "404 pool gone") if len(calls) == 1 else (True, "accepted")

    monkeypatch.setattr(sms, "_post", fake_post)

    ok, _detail = sms.send_code("112312")

    assert ok is True
    assert len(calls) == 2
    assert "MessagingServiceSid" in calls[0]
    assert "MessagingServiceSid" not in calls[1]
    assert calls[1]["From"] == "+16599033327"


def test_an_empty_code_is_never_sent(monkeypatch) -> None:
    _install(monkeypatch, FULL)
    monkeypatch.setattr(sms, "_post", lambda *a, **k: pytest.fail("no text for an empty code"))

    assert sms.send_code("  ") == (False, "no code to send")


def _outcome(decision: str, code: str) -> SimpleNamespace:
    return SimpleNamespace(
        decision=decision, code=code, target_domain="github.com", sender_domain="github.com"
    )


def test_only_a_would_be_filled_code_is_relayed(monkeypatch) -> None:
    """A text cannot be taken back: "present" stays in the card, only "autofill" buzzes."""
    _install(monkeypatch, FULL)
    sent: list[str] = []
    monkeypatch.setattr(
        sms, "send_code", lambda code, **kw: (sent.append(code) or (True, "accepted"))
    )

    relayed = watch._relay_sms(
        [
            _outcome("autofill", "112312"),
            _outcome("present", "1337858"),
            _outcome("refuse", "884422"),
            _outcome("autofill", ""),
        ]
    )

    assert relayed == 1
    assert sent == ["112312"]
