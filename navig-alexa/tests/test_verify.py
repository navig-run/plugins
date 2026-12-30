"""Amazon request verification: real RSA signatures, every documented rejection path."""

from __future__ import annotations

import datetime as dt

import pytest

from navig_alexa.verify import (
    RequestVerifier,
    VerificationError,
    application_id_of,
    check_timestamp,
    load_certificate,
    parse_timestamp,
    validate_cert_url,
    verify_request,
)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _verifier(aids, **kwargs) -> RequestVerifier:
    kwargs.setdefault("expected_skill_id", aids.app_id)
    kwargs.setdefault("cert_fetcher", lambda url: aids.bundle.pem)
    kwargs.setdefault("clock", _now)
    return RequestVerifier(**kwargs)


def test_a_genuine_signed_request_is_accepted(aids):
    body = aids.body()
    _verifier(aids).verify(aids.headers(body), body)


def test_the_module_level_helper_accepts_a_genuine_request(aids):
    body = aids.body()
    verify_request(
        aids.headers(body),
        body,
        expected_skill_id=aids.app_id,
        now=_now(),
        cert_fetcher=lambda url: aids.bundle.pem,
    )


def test_headers_are_case_insensitive(aids):
    body = aids.body()
    headers = {key.upper(): value for key, value in aids.headers(body).items()}
    _verifier(aids).verify(headers, body)


def test_a_tampered_body_is_rejected(aids):
    body = aids.body()
    headers = aids.headers(body)
    tampered = body.replace(b"desk lamp", b"front door")
    with pytest.raises(VerificationError, match="signature"):
        _verifier(aids).verify(headers, tampered)


def test_a_signature_from_another_key_is_rejected(aids):
    body = aids.body()
    other = aids.make_certificate()
    with pytest.raises(VerificationError, match="signature"):
        _verifier(aids).verify(aids.headers_with(other, body), body)


def test_a_missing_signature_header_is_rejected(aids):
    body = aids.body()
    headers = aids.headers(body)
    del headers["Signature"]
    with pytest.raises(VerificationError, match="Signature header"):
        _verifier(aids).verify(headers, body)


@pytest.mark.parametrize(
    "url",
    [
        "http://s3.amazonaws.com/echo.api/echo-api-cert.pem",
        "https://evil.example.com/echo.api/echo-api-cert.pem",
        "https://s3.amazonaws.com/not-echo-api/cert.pem",
        "https://s3.amazonaws.com:8443/echo.api/cert.pem",
        "https://user:pass@s3.amazonaws.com/echo.api/cert.pem",
        "https://s3.amazonaws.com/echo.api/cert.pem?next=evil",
        "https://s3.amazonaws.com/echo.api/cert.pem#fragment",
        "",
    ],
)
def test_only_the_amazon_certificate_url_is_accepted(url):
    with pytest.raises(VerificationError):
        validate_cert_url(url)


def test_the_documented_certificate_url_is_accepted(aids):
    assert validate_cert_url(aids.cert_url) == aids.cert_url


def test_a_certificate_without_the_echo_service_san_is_rejected(aids):
    impostor = aids.make_certificate(san="example.com")
    body = aids.body()
    verifier = RequestVerifier(
        cert_fetcher=lambda url: impostor.pem, clock=_now
    )
    with pytest.raises(VerificationError, match="Echo service"):
        verifier.verify(aids.headers_with(impostor, body), body)


def test_an_expired_certificate_is_rejected(aids):
    now = _now()
    expired = aids.make_certificate(
        not_before=now - dt.timedelta(days=10), not_after=now - dt.timedelta(days=1)
    )
    with pytest.raises(VerificationError, match="not currently valid"):
        load_certificate(expired.pem, now=now)


def test_the_certificate_must_be_pem(aids):
    with pytest.raises(VerificationError, match="PEM"):
        load_certificate(b"not a certificate", now=_now())


@pytest.mark.parametrize(
    "delta_seconds",
    [-200.0, 200.0, -1000.0],
)
def test_a_timestamp_outside_the_150_second_window_is_rejected(aids, delta_seconds):
    now = _now()
    body = aids.body()
    headers = aids.headers(body, timestamp=now + dt.timedelta(seconds=delta_seconds))
    with pytest.raises(VerificationError, match="150"):
        _verifier(aids).verify(headers, body)


def test_a_missing_timestamp_is_rejected(aids):
    body = aids.body()
    headers = aids.headers(body)
    del headers["Timestamp"]
    with pytest.raises(VerificationError, match="Timestamp"):
        _verifier(aids).verify(headers, body)


@pytest.mark.parametrize("raw", ["not-a-time", "2026-10-21T12:00:00", ""])
def test_a_malformed_timestamp_is_rejected(raw):
    with pytest.raises(VerificationError):
        check_timestamp(raw, now=_now())


def test_back_to_back_timestamps_are_within_window():
    now = _now()
    check_timestamp(now.strftime("%Y-%m-%dT%H:%M:%SZ"), now=now)


def test_timestamp_parsing_accepts_zulu_and_offsets():
    assert parse_timestamp("2026-10-21T12:00:00Z").tzinfo is not None
    assert parse_timestamp("2026-10-21T14:00:00+02:00") == parse_timestamp(
        "2026-10-21T12:00:00Z"
    )


def test_a_request_for_another_skill_is_rejected(aids):
    body = aids.body(application_id="amzn1.ask.skill.someone-else")
    with pytest.raises(VerificationError, match="different Alexa skill"):
        _verifier(aids).verify(aids.headers(body), body)


def test_a_request_without_an_application_id_is_rejected(aids):
    import json

    body = json.dumps({"request": {"type": "IntentRequest"}}).encode()
    with pytest.raises(VerificationError, match="application id"):
        _verifier(aids).verify(aids.headers(body), body)


def test_no_skill_id_configured_means_no_skill_id_check(aids):
    body = aids.body(application_id="amzn1.ask.skill.anything")
    verifier = RequestVerifier(
        cert_fetcher=lambda url: aids.bundle.pem, clock=_now, expected_skill_id=""
    )
    verifier.verify(aids.headers(body), body)


def test_the_certificate_is_cached_for_the_next_request(aids):
    calls = {"count": 0}

    def fetcher(url: str) -> bytes:
        calls["count"] += 1
        return aids.bundle.pem

    body = aids.body()
    verifier = RequestVerifier(cert_fetcher=fetcher, clock=_now)
    verifier.verify(aids.headers(body), body)
    verifier.verify(aids.headers(body), body)
    assert calls["count"] == 1


def test_a_rotated_certificate_is_refetched_once_before_refusing(aids):
    rotated = aids.make_certificate()
    pems = iter([aids.bundle.pem, rotated.pem])
    calls = {"count": 0}

    def fetcher(url: str) -> bytes:
        calls["count"] += 1
        return next(pems)

    body = aids.body()
    verifier = RequestVerifier(cert_fetcher=fetcher, clock=_now)
    verifier.verify(aids.headers(body), body)  # caches the first certificate
    verifier.verify(aids.headers_with(rotated, body), body)  # must refetch, then pass
    assert calls["count"] == 2


def test_application_id_is_read_from_the_parsed_request(aids):
    import json

    from navig_alexa.testkit import build_intent_request

    parsed = build_intent_request("DeviceOnIntent", {"device": "desk lamp"})
    assert application_id_of(parsed) == "amzn1.ask.skill.local-test"
    assert application_id_of(json.loads("{}")) == ""
