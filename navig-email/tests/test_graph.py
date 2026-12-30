"""Microsoft Graph: normalization, delta cursor, and the device-code protocol.

No tenant is needed to test this: the HTTP seam is injected, so the tests pin the two
things that break in the field — the shape Graph messages are translated into, and the
cursor that must survive a restart (or fail with the 404 the watch turns into a resync).
"""

from __future__ import annotations

import base64

import pytest

from navig_email import graph_auth
from navig_email.errors import ConnectorAPIError
from navig_email.graph import GraphMailbox, decode_cursor, encode_cursor, to_gmail_message


def raw_graph_message() -> dict:
    return {
        "id": "AAMk1",
        "conversationId": "CONV1",
        "internetMessageId": "<x@y>",
        "receivedDateTime": "2026-10-21T09:05:00Z",
        "subject": "112312 is your verification code",
        "bodyPreview": "112312 is your OTP code",
        "hasAttachments": False,
        "isDraft": False,
        "from": {"emailAddress": {"name": "Higgsfield", "address": "notifications@higgsfield.ai"}},
        "toRecipients": [{"emailAddress": {"address": "studio@example.com"}}],
        "body": {"contentType": "text", "content": "112312 is your OTP code for Higgsfield."},
        "internetMessageHeaders": [
            {"name": "Authentication-Results", "value": "mx.google.com; dmarc=pass"},
        ],
    }


def test_normalization_to_the_gmail_shape() -> None:
    shaped = to_gmail_message(raw_graph_message())
    assert shaped["id"] == "AAMk1"
    assert shaped["threadId"] == "CONV1"
    headers = {h["name"].lower(): h["value"] for h in shaped["payload"]["headers"]}
    assert headers["from"] == "Higgsfield <notifications@higgsfield.ai>"
    assert headers["to"] == "studio@example.com"
    assert headers["subject"].startswith("112312")
    assert "dmarc=pass" in headers["authentication-results"]
    assert GraphMailbox._extract_body(shaped["payload"]) .startswith("112312")
    assert int(shaped["internalDate"]) > 0


def test_html_body_is_flattened_to_text() -> None:
    raw = raw_graph_message()
    raw["body"] = {"contentType": "html", "content": "<p>Your code is <b>483920</b></p>"}
    shaped = to_gmail_message(raw)
    body = GraphMailbox._extract_body(shaped["payload"])
    assert "483920" in body
    assert "<b>" not in body


class FakeTransport:
    def __init__(self, responses: list[tuple[int, dict]] | None = None) -> None:
        self.responses = responses or []
        self.calls: list[tuple[str, str, dict, dict | None]] = []

    def __call__(self, method, url, headers, body):  # noqa: ANN001, ANN201
        self.calls.append((method, url, headers, body))
        if self.responses:
            return self.responses.pop(0)
        return 200, {"value": []}


def mailbox(transport: FakeTransport, state_path) -> GraphMailbox:
    return GraphMailbox("token", transport=transport, state_path=state_path)


@pytest.mark.asyncio
async def test_iter_message_ids_uses_filter_for_age_and_junk_for_spam(tmp_path) -> None:
    transport = FakeTransport([(200, {"value": [raw_graph_message()]})])
    ids = await mailbox(transport, tmp_path / "s.json").iter_message_ids(
        "newer_than:2y", limit=5
    )
    assert [i["id"] for i in ids] == ["AAMk1"]
    from urllib.parse import unquote_plus

    url = unquote_plus(transport.calls[0][1])
    assert "$filter=receivedDateTime ge" in url

    transport = FakeTransport([(200, {"value": [raw_graph_message()]})])
    await mailbox(transport, tmp_path / "s2.json").iter_message_ids(
        "subject:\"verification code\"", label_ids=["SPAM"], limit=5
    )
    junk_url = unquote_plus(transport.calls[0][1])
    assert "junkemail" in junk_url
    assert "$search=" in junk_url


@pytest.mark.asyncio
async def test_get_profile_reports_the_account_and_a_cursor(tmp_path) -> None:
    transport = FakeTransport([
        (200, {"mail": "dev@example.com", "userPrincipalName": "dev@example.com"}),
        (200, {"@odata.count": 10279}),
    ])
    profile = await mailbox(transport, tmp_path / "s.json").get_profile()
    assert profile["emailAddress"] == "dev@example.com"
    assert profile["messagesTotal"] == 10279
    assert profile["historyId"] == "graph:0"


def test_cursor_round_trip_and_rejection() -> None:
    link = "https://graph.microsoft.com/v1.0/me/messages/delta?$deltatoken=abc"
    cursor = encode_cursor(link)
    assert decode_cursor(cursor) == link
    with pytest.raises(ConnectorAPIError):
        decode_cursor("imap:1:2")
    with pytest.raises(ConnectorAPIError):
        decode_cursor("graph:0")


@pytest.mark.asyncio
async def test_delta_history_advances_the_stored_cursor(tmp_path) -> None:
    state = tmp_path / "state.json"
    delta = "https://graph.microsoft.com/v1.0/me/messages/delta?$deltatoken=next"
    transport = FakeTransport([
        (200, {"value": [raw_graph_message()], "@odata.deltaLink": delta}),
    ])
    box = mailbox(transport, state)
    first = await box.list_history(encode_cursor("https://graph.microsoft.com/v1.0/me/messages/delta?$deltatoken=prev"))
    assert first["history"][0]["messagesAdded"][0]["message"]["id"] == "AAMk1"
    assert decode_cursor(first["historyId"]) == delta
    assert state.exists()
    assert "next" in state.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_401_is_an_auth_error(tmp_path) -> None:
    from navig_email.errors import ConnectorAuthError

    transport = FakeTransport([(401, {"error": {"message": "expired"}})])
    with pytest.raises(ConnectorAuthError):
        await mailbox(transport, tmp_path / "s.json").get_profile()


def test_device_flow_start_and_poll(monkeypatch) -> None:
    saved: dict = {}
    monkeypatch.setattr(graph_auth, "save", lambda **kw: saved.update(kw))

    calls: list[tuple] = []

    def transport(method, url, headers, body):  # noqa: ANN001, ANN201
        calls.append(body)
        if "devicecode" in url:
            return 200, {"device_code": "DEV", "user_code": "ABCD-EFGH",
                         "verification_uri": "https://microsoft.com/devicelogin",
                         "interval": 1, "expires_in": 60}
        if body and body.get("grant_type", "").startswith("urn:ietf"):
            if len([c for c in calls if c and c.get("grant_type", "").startswith("urn:ietf")]) == 1:
                return 400, {"error": "authorization_pending"}
            return 200, {"access_token": "AT", "refresh_token": "RT"}
        if "graph.microsoft.com" in url:
            return 200, {"mail": "operator@example.com"}
        return 200, {}

    flow = graph_auth.start_device_flow("client-1", transport=transport)
    assert flow["user_code"] == "ABCD-EFGH"
    identity = graph_auth.poll_device_flow(
        "client-1", "DEV", transport=transport, sleep=lambda _s: None, interval=0, expires_in=30
    )
    assert identity["account"] == "operator@example.com"
    assert saved["refresh_token"] == "RT"
    assert saved["client_id"] == "client-1"


def test_client_id_resolution_order(monkeypatch) -> None:
    monkeypatch.setenv("NAVIG_GRAPH_CLIENT_ID", "env-client")
    monkeypatch.setattr(graph_auth, "load", lambda: {"client_id": ""})
    assert graph_auth.client_id() == "env-client"
    assert graph_auth.client_id("explicit") == "explicit"


def test_encode_cursor_is_url_safe() -> None:
    cursor = encode_cursor("https://x/?token=a b&c")
    assert base64.urlsafe_b64decode(cursor.split(":", 1)[1] + "===").decode() in (
        "https://x/?token=a b&c",
    )
