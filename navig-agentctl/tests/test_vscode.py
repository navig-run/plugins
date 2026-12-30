"""CDP transport guards and the Claude Code webview driver (no real IDE needed)."""

from __future__ import annotations

import json

import pytest

from navig_agentctl import vscode


class FakeWS:
    """Minimal websocket double: replies to the most recent CDP request id."""

    def __init__(self, values: list | None = None):
        self.values = list(values or [])
        self.sent: list[dict] = []
        self.closed = False

    def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    def recv(self, timeout: float | None = None) -> str:
        # Input.* commands (typing, keys, mouse) are fire-and-forget: they must not consume
        # a scripted evaluate() reply, or every newline would shift the whole sequence.
        method = str(self.sent[-1].get("method") or "")
        value = {} if method.startswith("Input.") else (self.values.pop(0) if self.values else {})
        return json.dumps(
            {"id": self.sent[-1]["id"], "result": {"result": {"type": "object", "value": value}}}
        )

    def close(self) -> None:
        self.closed = True


def _target() -> vscode.IDETarget:
    return vscode.IDETarget(
        id="target-1", title="", url="", ws_url="ws://127.0.0.1:9411/devtools/page/target-1"
    )


def test_cdp_refuses_a_non_loopback_endpoint():
    with pytest.raises(vscode.VSCodeError) as exc:
        vscode.CDPSession("ws://10.0.0.5:9222/devtools/page/x")
    assert exc.value.code == "INVALID_INPUT"


def test_forbidden_methods_are_refused_before_anything_is_sent():
    ws = FakeWS()
    with vscode.CDPSession("ws://127.0.0.1:9411/x", session_factory=lambda url: ws) as session:
        for method in sorted(vscode.FORBIDDEN_METHODS):
            with pytest.raises(vscode.VSCodeError) as exc:
                session.call(method)
            assert exc.value.code == "PERMISSION_DENIED"
    assert ws.sent == []
    assert ws.closed is True  # disconnect only


def test_parse_debug_ports_finds_the_flag_and_ignores_other_processes():
    rows = vscode.parse_debug_ports(
        [
            {
                "pid": 12,
                "exe": r"C:\Program Files\Microsoft VS Code\Code.exe",
                "cmdline": ["Code.exe", "--remote-debugging-port=9411", "E:/projects/apps/navig"],
            },
            {
                "pid": 99,
                "exe": r"C:\Program Files\Microsoft VS Code\Code.exe",
                "cmdline": ["Code.exe", "--type=renderer", "--remote-debugging-port=9411"],
            },
            {"pid": 13, "exe": "chrome.exe", "cmdline": ["chrome.exe", "--type=renderer"]},
        ]
    )
    assert rows == [
        {
            "pid": 12,
            "port": 9411,
            "exe": r"C:\Program Files\Microsoft VS Code\Code.exe",
            "product": "vscode",
        }
    ]


def test_classify_product_uses_exe_then_user_agent():
    assert vscode.classify_product(r"C:\Apps\Cursor\Cursor.exe") == "cursor"
    assert vscode.classify_product("", "Mozilla/5.0 Code/1.142.0 Chrome/150 Electron/43") == "vscode"
    assert vscode.classify_product("", "Mozilla/5.0 Chrome/150") == ""


def test_attach_verifies_a_real_workbench_not_just_a_port(monkeypatch):
    version = {
        "User-Agent": "Mozilla/5.0 Code/1.142.0 Chrome/150 Electron/43",
        "webSocketDebuggerUrl": "ws://127.0.0.1:9500/devtools/browser/x",
    }
    targets = [
        {
            "type": "page",
            "title": "navig - Visual Studio Code",
            "url": "vscode-file://vscode-app/c:/Code/resources/app/out/vs/code/electron-browser/workbench/workbench.html",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9500/devtools/page/p1",
        }
    ]

    def fake_http(port, path, timeout=4.0):
        return version if path == "/json/version" else targets

    monkeypatch.setattr(vscode, "http_json", fake_http)
    monkeypatch.setattr(
        vscode,
        "discover_debug_ports",
        lambda: [{"pid": 1, "port": 9500, "exe": "Code.exe", "product": "vscode"}],
    )
    ide = vscode.IDE.attach(session_factory=lambda url: FakeWS([True]))
    assert ide.product == "vscode"
    assert ide.port == 9500
    assert ide.page.ws_url.endswith("/p1")


def test_attach_refuses_an_electron_app_that_is_not_an_editor(monkeypatch):
    version = {
        "User-Agent": "Mozilla/5.0 Chrome/150 Electron/43",
        "webSocketDebuggerUrl": "ws://127.0.0.1:9500/devtools/browser/x",
    }
    monkeypatch.setattr(vscode, "http_json", lambda port, path, timeout=4.0: version)
    monkeypatch.setattr(
        vscode,
        "discover_debug_ports",
        lambda: [{"pid": 2, "port": 9500, "exe": "slack.exe", "product": ""}],
    )
    with pytest.raises(vscode.VSCodeError) as exc:
        vscode.IDE.attach(session_factory=lambda url: FakeWS([False]))
    assert exc.value.code == "CDP_NOT_VERIFIED"
    assert "VS Code workbench" in str(exc.value)


def test_layout_is_parsed_into_groups_tabs_and_frames():
    payload = {
        "workbench": True,
        "title": "navig - Visual Studio Code",
        "groups": [{"i": 0, "x": 0, "width": 600}, {"i": 1, "x": 600, "width": 600}],
        "tabs": [
            {"title": "Build", "group": 0, "active": True, "width": 100},
            {"title": "In flight", "group": 1, "active": True, "width": 100},
        ],
        "frames": [{"group": 1, "visible": True, "url_id": "9f9f"}],
    }
    ws = FakeWS([payload])
    ide = vscode.IDE(
        port=9411,
        pid=1,
        product="vscode",
        user_agent="Code/1",
        page=_target(),
        session_factory=lambda url: ws,
    )
    layout = ide.layout()
    assert [group["index"] for group in layout["groups"]] == [0, 1]
    assert layout["tabs"][1]["title"] == "In flight"
    assert layout["frames"][0]["url_id"] == "9f9f"


def test_send_types_sends_and_verifies_the_composer_emptied():
    text = "Finish this task end-to-end now."
    ws = FakeWS(
        [
            {"reachable": True, "has_composer": True},                       # wait_ready
            {"reachable": True, "value": "", "send_disabled": True, "working": False},
            {"ok": True, "focused": True},                                   # focus
            {"reachable": True, "value": text, "send_disabled": False, "working": False},
            {"ok": True},                                                    # click send
            {"reachable": True, "value": "", "working": True},               # observed
        ]
    )
    view = vscode.ClaudeView(_target(), session_factory=lambda url: ws)
    result = view.send(text)
    assert result == {"sent": True, "working": True, "composer_empty": True}
    kinds = [message.get("method") for message in ws.sent]
    assert "Input.insertText" in kinds
    insert = next(m for m in ws.sent if m.get("method") == "Input.insertText")
    assert insert["params"]["text"] == text


def test_send_accepts_contenteditable_blank_line_normalization():
    text = "Finish this task.\n\nTask: X\n\nRules:\n- go"
    rendered = "Finish this task.\n\n\nTask: X\n\n\nRules:\n- go"  # extra \n per blank line
    ws = FakeWS(
        [
            {"reachable": True, "has_composer": True},
            {"reachable": True, "value": "", "send_disabled": True, "working": False},
            {"ok": True},
            {"reachable": True, "value": rendered, "send_disabled": False, "working": False},
            {"ok": True},
            {"reachable": True, "value": "", "working": True},
        ]
    )
    view = vscode.ClaudeView(_target(), session_factory=lambda url: ws)
    assert view.send(text)["sent"] is True
    inserts = [m for m in ws.sent if m.get("method") == "Input.insertText"]
    assert [m["params"]["text"] for m in inserts] == [
        "Finish this task.", "Task: X", "Rules:", "- go"
    ]


def test_send_refuses_a_busy_session():
    ws = FakeWS(
        [
            {"reachable": True, "has_composer": True},
            {"reachable": True, "has_composer": True, "working": True},
        ]
    )
    view = vscode.ClaudeView(_target(), session_factory=lambda url: ws)
    with pytest.raises(vscode.VSCodeError) as exc:
        view.send("anything")
    assert exc.value.code == "APP_UNRESPONSIVE"
    assert all(m.get("method") != "Input.insertText" for m in ws.sent)


def test_send_fails_closed_when_the_composer_never_updates():
    ws = FakeWS(
        [
            {"reachable": True, "has_composer": True},
            {"reachable": True, "value": "", "send_disabled": True, "working": False},
            {"ok": True},
            {},
            {"reachable": True, "value": "dropped", "send_disabled": False, "working": False},
        ]
    )
    view = vscode.ClaudeView(_target(), session_factory=lambda url: ws)
    with pytest.raises(vscode.VSCodeError) as exc:
        view.send("anything")
    assert exc.value.code == "VERIFICATION_FAILED"

def test_sidebar_title_matching_prefers_unique_prefix():
    rows = [
        {"session_id": "a" * 36, "name": "Navig Lens toolkits", "status": "running"},
        {"session_id": "b" * 36, "name": "Navig Lens Bubble implementation", "status": "idle"},
    ]
    assert vscode.match_sidebar_rows(rows, "Navig Lens toolkits")[0]["session_id"] == "a" * 36
    # a truncated tab title matches the full name; an ambiguous prefix matches nothing
    assert vscode.match_sidebar_rows(rows, "Navig Lens\u2026") == []
    assert vscode.match_sidebar_rows(rows, "Navig Lens tool")[0]["session_id"] == "a" * 36

def test_title_matches_truncated_tab_label_both_ways():
    # Store titles come from the sidebar (full); editor tab labels are CSS-truncated.
    assert vscode._title_matches(
        "Chrome Extension Sidebar and Menus", ["Chrome Extension Sidebar an\u2026"]
    )
    assert vscode._title_matches("NAVIG AI Control", ["NAVIG AI Control"])
    assert not vscode._title_matches("NAVIG AI Control", ["Something else entirely"])

def test_match_tab_groups_fails_closed_on_collision():
    tabs = [
        {"title": "Navig Lens toolkit", "group": 0},
        {"title": "Navig Lens toolkits", "group": 1},
        {"title": "Chrome Extension Sidebar an\u2026", "group": 2},
    ]
    # an exact label wins over a longer one
    assert vscode._match_tab_groups(tabs, "Navig Lens toolkit") == [0]
    # no exact label, two prefix matches -> callers must refuse to guess
    assert sorted(vscode._match_tab_groups(tabs, "Navig Lens")) == [0, 1]
    # an unambiguous truncated label resolves to one group
    assert vscode._match_tab_groups(tabs, "Chrome Extension Sidebar and Menus") == [2]
    assert vscode._match_tab_groups(tabs, "") == []


def test_send_fails_closed_when_a_multiline_prompt_collapses():
    text = "Line one\nLine two\nLine three"
    ws = FakeWS(
        [
            {"reachable": True, "has_composer": True},
            {"reachable": True, "value": "", "send_disabled": True, "working": False},
            {"ok": True},
            # The composer collapsed everything into one run-on line.
            {"reachable": True, "value": "Line one Line two Line three", "send_disabled": False, "working": False},
        ]
    )
    view = vscode.ClaudeView(_target(), session_factory=lambda url: ws)
    with pytest.raises(vscode.VSCodeError) as exc:
        view.send(text)
    assert exc.value.code == "VERIFICATION_FAILED"
    assert "lines" in exc.value.message
    assert all(m.get("method") != "Input.dispatchMouseEvent" for m in ws.sent)
