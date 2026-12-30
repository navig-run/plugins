"""The mail that reached the operator as "One-time code" on 2026-11-27 and was not one.

Each case keeps the shape that misfired, with the personal parts replaced: a newsletter whose
only number scored on shape alone, a promotion with a six-digit id, a card-added notice that
quotes the card's last four, a deal alert whose "manage alerts" URL carries ``require_auth``,
and a new-login notice that was labelled as account recovery.
"""

from __future__ import annotations

from navig_email import priority
from navig_email.otp import cards, extractor, service


def msg(subject: str, body: str, sender: str) -> dict:
    return {
        "subject": subject,
        "body": body,
        "snippet": body[:120],
        "from": sender,
        "headers": {},
        "date": "2026-11-27T17:00:00+00:00",
    }


def test_a_newsletter_number_with_no_context_is_not_a_code() -> None:
    m = msg(
        "Quelles sont vos destinations de rêve ?",
        "Découvrez nos offres.\nVol 4852 vers Lisbonne dès maintenant.\n" + "Texte " * 200,
        "Airline <news@updates.airline-mail.example>",
    )
    out = extractor.extract(m)
    assert out.decision == "ignore"
    assert out.reason == "a number with no sign-in context"
    assert priority.classify(m) == ""


def test_a_six_digit_promotion_id_is_not_a_code() -> None:
    m = msg(
        "Сезон скидок почти завершён",
        "Покупки стали ещё удобнее\n228811\nСмотреть подборку",
        "Shop <notify@selections.shop.example>",
    )
    assert extractor.extract(m).decision == "ignore"
    assert priority.classify(m) == ""


def test_a_cards_last_four_digits_are_not_a_code() -> None:
    m = msg(
        "Alex, you added a new card to use with Google Pay",
        "Your Mastercard •••• 7266 is now saved in Google Wallet. You're ready to make payments.",
        "Google Pay <googlepay-noreply@google.com>",
    )
    assert extractor.extract(m).decision == "ignore"


def test_a_deal_alert_manage_link_is_not_a_magic_link() -> None:
    m = msg(
        "Nouveau deal pour votre alerte « mini pc »",
        "Un deal correspond à votre alerte !\nhttps://deals.example/bons-plans/ecran-pc-27\n"
        "Gérer mes alertes : https://deals.example/alerts/manage?require_auth=1",
        "Deals <ne-pas-repondre@deals.example>",
    )
    out = extractor.extract(m)
    assert out.decision == "ignore"
    assert out.magic_links == []
    assert priority.classify(m) == ""


def test_a_real_sign_in_code_still_presents() -> None:
    m = msg(
        "Your login verification code",
        "Here is your verification code:\n482913\nIt expires in 10 minutes.",
        "Example <noreply@example.com>",
    )
    assert extractor.extract(m).decision in ("autofill", "present")


def test_a_new_login_notice_is_a_security_alert() -> None:
    m = msg(
        "[Alert] New login from a different IP address",
        "Your account was accessed from a new IP address. If you recognize this activity, no "
        "further action is required. Enable two-factor authentication.",
        "Cloud <noreply@notify.cloud.example>",
    )
    assert priority.classify(m) == "security"


def test_a_code_with_no_open_flow_gets_no_empty_card() -> None:
    sent: list[str] = []
    orphan = service.OtpOutcome(decision="present", reason="plausible but not certain", sender_domain="x.example")
    assert cards.send([orphan], notify=lambda text, keyboard=None: sent.append(text) or True) == 0
    assert sent == []


# ── 2026-12-02: a review comment on a PR rang as "One-time code" with the PR number ──────


def test_a_reply_to_a_pr_thread_is_status_mail_not_a_code() -> None:
    """``Re:`` hid the ``[org/repo]`` prefix, and ``(PR #2110)`` scored 0.93 as a code."""
    m = msg(
        "Re: [acme/app] fix(obs): hold the air before publishing (PR #2110)",
        "chatgpt-codex-connector[bot] left a comment (acme/app#2110)\n"
        '<!-- codex-review-state:v1 {"code_review":{"commit_sha":"6b7e36ead4131848"}} -->\n'
        "Codex Review: Didn't find any major issues.",
        "chatgpt-codex-connector[bot] <notifications@github.com>",
    )
    out = extractor.extract(m)
    assert out.decision == "ignore" and "status notification" in out.reason
    assert priority.classify(m) == ""


def test_a_hash_number_is_a_reference_not_a_code() -> None:
    """``#2109`` names a PR, an order or a ticket — even without a notification subject."""
    m = msg(
        "Update on your request (#2109)",
        "We looked at #2109 and replied in the thread.",
        "Support <help@shop.example>",
    )
    assert extractor.extract(m).decision == "ignore"
    assert priority.classify(m) != "otp"


def test_a_forwarded_real_code_still_presents() -> None:
    m = msg(
        "Fwd: Your verification code",
        "Your verification code is 482913. It expires in 10 minutes.",
        "Me <me@mail.example>",
    )
    out = extractor.extract(m)
    assert out.decision in ("autofill", "present") and out.value == "482913"


def test_a_code_written_with_a_hash_beside_its_anchor_still_presents() -> None:
    m = msg(
        "Sign in to Example",
        "Your one-time code: #482913",
        "Example <no-reply@example.com>",
    )
    out = extractor.extract(m)
    assert out.decision in ("autofill", "present") and out.value == "482913"


def test_an_author_page_link_is_not_a_sign_in_link() -> None:
    # 2026-12-11: a Deep View newsletter reached the operator as "One-time code". Its
    # prose was about AI and identity verification (so the sign-in-context gate passed)
    # and its byline linked /author/<name> — "author" begins with "auth".
    m = msg(
        "Could AI's labor savings cost the economy more?",
        "Banks are using AI agents for identity verification and fraud review.\n"
        "By Jason Hiner https://www.thedeepview.com/author/jason-hiner\n"
        "More from our writers https://www.thedeepview.com/authors\n" + "Texte " * 200,
        "The Deep View <newsletter@thedeepview.co>",
    )
    out = extractor.extract(m)
    assert out.magic_links == []
    assert out.decision == "ignore"
    assert priority.classify(m) == ""


def test_real_auth_links_still_count_as_sign_in_links() -> None:
    from navig_email.otp import regexes

    for url in (
        "https://app.example.com/auth/verify?token=abc123def456",
        "https://accounts.example.com/oauth/authorize?client_id=x&state=y",
        "https://example.com/login/authenticate?code=xyz",
        "https://example.com/authorization/confirm?t=1",
    ):
        assert regexes.find_magic_links(f"Sign in: {url}") == [url], url
