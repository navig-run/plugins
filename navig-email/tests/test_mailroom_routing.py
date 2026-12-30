"""Routing across several forwarded mailboxes: identity, dedupe, and the priority lane.

The owner's setup forwards everything everywhere, so these three behaviours are what keep the
mailroom honest: the recipient decides the identity, one Message-ID is one mail, and a code or
a password reset never waits behind a digest.
"""

from __future__ import annotations

import yaml

from navig_email import identity, priority, state
from navig_email.space import MailroomPaths


def make_space(tmp_path) -> MailroomPaths:
    (tmp_path / ".navig").mkdir()
    (tmp_path / "mailroom").mkdir()
    (tmp_path / ".navig" / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "mailroom": {
                    "identities": {
                        "company": {"label": "Cybesis", "addresses": ["work@example.com", "studio@example.com"]},
                        "money": {"label": "Money", "addresses": ["money@example.com"]},
                        "private": {"label": "Private", "addresses": ["private@example.com"]},
                        "dev": {"label": "Computers", "addresses": ["dev@example.com"]},
                        "priority": {"label": "Priority", "addresses": ["priority@example.com"]},
                    },
                    "priority": {"enabled": True, "label": "🔐 Priority"},
                }
            }
        ),
        encoding="utf-8",
    )
    return MailroomPaths(tmp_path)


def test_identity_comes_from_the_recipient_address(tmp_path) -> None:
    paths = make_space(tmp_path)
    msg = {"to": "Cybesis <work@example.com>", "from": "a@b.example"}
    assert identity.for_message(msg, paths=paths, account="money@example.com") == ["company"]
    assert identity.primary(msg, paths=paths, account="money@example.com") == "company"


def test_identity_falls_back_to_the_read_account(tmp_path) -> None:
    paths = make_space(tmp_path)
    msg = {"to": "someone@elsewhere.tld", "from": "a@b.example"}
    assert identity.primary(msg, paths=paths, account="dev@example.com") == "dev"


def test_delivered_to_header_is_used_when_forwarded(tmp_path) -> None:
    paths = make_space(tmp_path)
    msg = {"to": "x@y.tld", "headers": {"delivered-to": "money@example.com"}}
    assert identity.primary(msg, paths=paths) == "money"


def test_unknown_address_is_unclassified(tmp_path) -> None:
    paths = make_space(tmp_path)
    assert identity.primary({"to": "nobody@nowhere.tld"}, paths=paths) == ""


def test_one_message_id_is_claimed_once(tmp_path) -> None:
    paths = make_space(tmp_path)
    assert state.claim_message(paths, "<abc@mail.example>") is True
    assert state.claim_message(paths, "<ABC@mail.example>") is False
    assert state.claim_message(paths, "<other@mail.example>") is True
    # A missing Message-ID is always its own claim.
    assert state.claim_message(paths, "") is True


def test_each_mailbox_keeps_its_own_cursor(tmp_path) -> None:
    paths = make_space(tmp_path)
    for account in ("a@gmail.com", "b@gmail.com"):
        st = state.load(paths, account)
        st["history_id"] = f"imap:1:{account[:1]}{len(account)}"
        state.save(paths, st, account)
    assert state.load(paths, "a@gmail.com")["history_id"] != state.load(paths, "b@gmail.com")["history_id"]
    assert state.state_file(paths, "a@gmail.com") != state.state_file(paths, "b@gmail.com")


def test_priority_lane_finds_codes_and_recovery_but_not_newsletters() -> None:
    otp = {"subject": "112312 is your verification code", "body": "112312 is your code", "from": "a@b"}
    recovery = {"subject": "Reset your password", "body": "Use the link below", "from": "a@b"}
    security = {"subject": "Security alert", "body": "App password created to sign in to your account", "from": "a@b"}
    news = {"subject": "Weekly product news", "body": "Our roadmap for the quarter", "from": "a@b"}
    assert priority.classify(otp) == "otp"
    assert priority.classify(recovery) == "recovery"
    assert priority.classify(security) == "security"
    assert priority.classify(news) == ""


def test_body_boilerplate_is_not_an_alert() -> None:
    """Both arrived as "Account recovery" on 2026-12-03: the words were in the body only."""
    amazon = {
        "from": "Amazon.fr <shipment-tracking@amazon.fr>",
        "subject": "Out for delivery: 'Govee Floor Lamp for Living...'",
        "body": "Your Orders | Your Account | Buy Again. Track your package. "
        "Amazon will never ask you for your password or a one-time password by email.",
    }
    newsletter = {
        "from": "Humans at Magica <humans@mail.galaxy.ai>",
        "subject": "Claude did math homework",
        "body": "The NSA panics about encryption; leaked credentials hit a bank account; "
        "researchers flag suspicious activity and unusual activity on new sign-ins.",
    }
    assert priority.classify(amazon) == ""
    assert priority.classify(newsletter) == ""


def test_real_alerts_still_reach_the_lane() -> None:
    assert priority.classify({"subject": "Reset your password", "body": "", "from": "a@b"}) == "recovery"
    assert priority.classify({"subject": "Account recovery requested", "body": "", "from": "a@b"}) == "recovery"
    assert priority.classify({"subject": "Réinitialisation de votre mot de passe", "body": "", "from": "a@b"}) == "recovery"
    assert priority.classify({"subject": "New sign-in to your account", "body": "", "from": "a@b"}) == "security"


def test_lane_collapses_identical_alerts_and_counts_copies(tmp_path) -> None:
    paths = make_space(tmp_path)
    base = {
        "from": "Google <no-reply@accounts.google.com>",
        "subject": "Security alert for dev@example.com",
        "body": "App password created to sign in to your account",
        "date": "2026-10-23T09:44:00+00:00",
    }
    items = priority.lane_items(
        [{**base, "id": "m1", "thread_id": "t1"}, {**base, "id": "m2", "thread_id": "t2"}],
        paths=paths,
    )
    assert len(items) == 1
    assert items[0]["copies"] == 2
    assert items[0]["rule"] == "Security alert"


def test_lane_items_carry_the_identity_and_kind(tmp_path) -> None:
    paths = make_space(tmp_path)
    msg = {
        "id": "m1", "thread_id": "t1", "from": "a@b", "subject": "Reset your password",
        "body": "link", "date": "2026-10-21T08:53:00+00:00", "identity": "money",
    }
    items = priority.lane_items([msg], paths=paths, account="money@example.com")
    assert items[0]["priority"] == "recovery"
    assert items[0]["identity"] == "money"
    assert items[0]["rule"] == "Account recovery"
