"""The rule notification is a message you can act on, not a wall of text.

Pins the three things the operator asked for after the first live notification: readable
formatting (the preheader noise gone), a rule name that does not swallow the message, and
Read / Reply / Archive / Filter / Open buttons per matched mail.
"""

from __future__ import annotations

import pytest

from navig_email import actions, notice


def item(**overrides) -> dict:
    base = {
        "id": "1a1582f52580ac98",
        "thread_id": "1a1582f52580ac98",
        "from": "Microsoft <news@microsoft.com>",
        "subject": "Dernier rappel : Quantum Safe le 27 octobre",
        "snippet": "Ce message ne s'affiche pas correctement ? Voir dans le navigateur "
                   "Sovereignty Sessions sur l’IA souveraine, Quantum-safe et Open Source",
        "date": "2026-10-21T08:53:00+00:00",
        "url": "https://mail.google.com/mail/#all/1a1582f52580ac98",
        "rule": "Échéances (miroir de .navig/inbox/routes.yaml \"#echeances\")",
    }
    base.update(overrides)
    return base


def test_render_has_blocks_and_drops_preheader_noise() -> None:
    text, _ = notice.render([item()])
    assert "Dernier rappel" in text
    assert "Microsoft" in text
    assert notice._time("2026-10-21T08:53:00+00:00") in text
    assert "ne s'affiche pas correctement" not in text
    assert "Voir dans le navigateur" not in text
    assert "Sovereignty Sessions" in text


def test_snippet_is_collapsed_and_bounded() -> None:
    noisy = "  <p>Hello</p>\n\n   world  " + "x" * 500
    cleaned = notice.clean_snippet(noisy)
    assert "<p>" not in cleaned
    assert "\n" not in cleaned
    assert len(cleaned) <= notice.SNIPPET_CHARS + 1


def test_buttons_carry_tokens_not_message_content(monkeypatch) -> None:
    from navig_email import tg

    monkeypatch.setattr("navig_email.plugin.buttons_supported", lambda: True)
    monkeypatch.setattr(tg, "make", lambda action, args, **kw: f"mr:tok-{action}")
    rows = notice.buttons(item())
    assert rows is not None and rows[0]
    labels = " ".join(b["text"] for row in rows for b in row)
    open_button, close_button = rows[-1]
    assert "Open" in open_button["text"] and open_button["url"].startswith("https://mail.google")
    assert close_button["callback_data"] == "mr:tok-em.close"
    for word in ("Read", "Reply", "Archive", "Filter"):
        assert word in labels
    payload = str(rows)
    assert "Quantum" not in payload and "Microsoft" not in payload
    assert "mr:tok-em.reply" in payload


def test_no_buttons_when_the_install_cannot_route_them(monkeypatch) -> None:
    monkeypatch.setattr("navig_email.plugin.buttons_supported", lambda: False)
    assert notice.buttons(item()) is None


def test_too_many_matches_are_summarised_not_truncated_silently() -> None:
    text, _ = notice.render([item(id=str(i), subject=f"Mail {i}") for i in range(notice.LISTED + 2)])
    assert text.count("\n• ") == notice.LISTED and "and 2 more" in text


def test_title_is_escaped() -> None:
    text, _ = notice.render([item(subject="<script>x</script>")])
    assert "<script>" not in text
    assert "&lt;" in text


class _Connector:
    async def modify_message(self, message_id, *, add=None, remove=None):  # noqa: ANN001, ANN201
        class _Result:
            success = True
            error = None

        return _Result()


@pytest.mark.asyncio
async def test_a_notify_action_records_a_structured_item() -> None:
    out = actions.Outcome()
    await actions.apply(
        _Connector(),
        {
            "id": "m1", "thread_id": "t1", "from": "A <a@example.com>", "subject": "Subject",
            "snippet": "Snippet", "date": "2026-10-21T08:53:00+00:00", "url": "https://x",
        },
        {"id": "r1", "name": "Echeances"},
        [actions.Action("notify", "telegram")],
        labels=actions.LabelCache(_Connector(), {}),
        dry_run=False,
        out=out,
    )
    assert out.notifications and "Echeances" in out.notifications[0]
    assert out.items[0]["id"] == "m1"
    assert out.items[0]["thread_id"] == "t1"
    assert out.items[0]["rule"] == "Echeances"
