import sys
from pathlib import Path

import pytest

# navig_email is editable-installed against the MAIN checkout; put THIS worktree's
# package first so tests exercise the code under test, not the installed copy.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # `from fake_gmail import …`


@pytest.fixture(autouse=True)
def _isolated_mailroom(tmp_path, monkeypatch):
    """No test may touch the operator's real mailroom store or notify router.

    Without this a CLI test that sends through the outbox wrote ``~/.navig/data/mailroom.db``
    and posted "Reply sent" into the live notify feed. Every test gets its own store, and the
    outbox notifier records events instead of dispatching them (``mailroom_events``).
    """
    from navig_email import outbox

    # The Feed, its switches and the incident store all live under the data dir.
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_MAILROOM_DB", str(tmp_path / "mailroom-test.db"))
    events: list[tuple[str, str, str]] = []
    monkeypatch.setattr(outbox, "NOTIFIER", lambda ev, job, note="": events.append((ev, job["job_id"], note)))
    yield events


@pytest.fixture(autouse=True)
def _english_cards(monkeypatch):
    """Card labels in English, whatever ``user.language`` this machine has.

    The card framework's Close/Back follow the operator's language; read from the
    real global config, a Russian install drew "Закрыть" where these tests pin "Close".
    """
    from navig.core import i18n

    monkeypatch.setattr(i18n, "current_language", lambda: "en")


@pytest.fixture
def mailroom_events(_isolated_mailroom):
    return _isolated_mailroom


class FakeTelegram:
    """Telegram behind the real Feed: what the chat holds, with nothing leaving the machine."""

    def __init__(self) -> None:
        self.chat: dict[int, dict] = {}
        self.rang = 0

    def send(self, *, target, message, parse_mode="HTML", reply_markup=None, **_kw):
        from navig.telegram import send_receipts

        self.rang += 1
        number = 100 + self.rang
        self.chat[number] = {"text": message, "rows": (reply_markup or {}).get("inline_keyboard") or []}
        send_receipts.note({"message_id": number, "chat": {"id": int(target)}, "date": 1})
        return {"ok": True}

    def call(self, method, payload):
        number = payload["message_id"]
        if number not in self.chat:
            return {"ok": False, "description": "Bad Request: message to edit not found"}
        if method == "deleteMessage":
            del self.chat[number]
        else:
            self.chat[number] = {"text": payload["text"], "rows": payload["reply_markup"]["inline_keyboard"]}
        return {"ok": True}

    @property
    def cards(self) -> list[str]:
        return [card["text"] for card in self.chat.values()]


@pytest.fixture
def telegram(monkeypatch):
    from navig.messaging import notify_operator
    from navig.notify import store, telegram_routes

    fake = FakeTelegram()
    monkeypatch.setattr(store, "_initialised", None)
    monkeypatch.setattr(notify_operator, "resolve_operator_chat_id", lambda: "42")
    monkeypatch.setattr("navig.telegram.api.telegram_send", fake.send)
    monkeypatch.setattr(telegram_routes, "_call", fake.call)
    monkeypatch.setattr("navig_email.plugin.buttons_supported", lambda: True)
    return fake
