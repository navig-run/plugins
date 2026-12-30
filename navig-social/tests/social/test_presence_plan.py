"""presence plan — registry accounts joined with connected accounts (pure join).

The cases are the owner's real registry shapes that each broke a naive matcher:
a label that is a person's name, a default account with no label, a brand shared
by a Page and a personal profile, and a channel known only by its brand name.
"""

from __future__ import annotations

from navig_social.presence_plan import plan_rows

PUBLISHERS = {"facebook", "instagram", "linkedin", "youtube", "threads", "telegram",
              "twitter", "discord"}


def _acc(platform, handle, brand, display=None, status="fetched", url=""):
    return {"platform": platform, "handle": handle, "brand": brand,
            "display_name": display, "snapshot_status": status, "url": url}


def _state(rows, platform, handle):
    return next(r for r in rows if r["platform"] == platform and r["handle"] == handle)


def test_handle_substring_of_connected_page_label_is_publishing():
    rows = plan_rows([_acc("facebook", "cybesis", "cybesis")],
                     {"facebook": [{"id": "", "label": "Cybesis Studios", "default": True}]},
                     PUBLISHERS)
    assert rows[0]["state"] == "publishing"


def test_brand_alone_never_marks_a_personal_profile_connected():
    """The bug: brand 'cybesis' matched 'Cybesis Studios' for the owner's profile."""
    accounts = [_acc("facebook", "cybesis", "cybesis"),
                _acc("facebook", "smizez", "cybesis", display="Serio Mize")]
    rows = plan_rows(accounts,
                     {"facebook": [{"id": "", "label": "Cybesis Studios", "default": True}]},
                     PUBLISHERS)
    assert _state(rows, "facebook", "cybesis")["state"] == "publishing"
    assert _state(rows, "facebook", "smizez")["state"] == "profile"


def test_single_connected_and_single_registry_row_pair_up():
    rows = plan_rows([_acc("linkedin", "smizez", "cybesis")],
                     {"linkedin": [{"id": "Dx6", "label": "Serio Mize", "default": True}]},
                     PUBLISHERS)
    assert rows[0]["state"] == "publishing"
    assert "Serio Mize" in rows[0]["next_step"]


def test_connected_label_equal_to_brand_with_one_row_matches():
    """@sch8ma has no display name; the channel is titled after the brand."""
    accounts = [_acc("youtube", "@sch8ma", "schema"),
                _acc("youtube", "@somaleto", "somaleto", display="SOMALETO")]
    rows = plan_rows(accounts,
                     {"youtube": [{"id": "UC1", "label": "SCHEMA", "default": True}]},
                     PUBLISHERS)
    assert _state(rows, "youtube", "@sch8ma")["state"] == "publishing"
    assert _state(rows, "youtube", "@somaleto")["state"] == "connectable"


def test_multi_account_instagram_matches_each_handle():
    accounts = [_acc("instagram", "cybesis", "cybesis"),
                _acc("instagram", "miztizm", "miztizm")]
    rows = plan_rows(accounts, {"instagram": [
        {"id": "1784", "label": "@cybesis", "default": True},
        {"id": "1785", "label": "@cxemax", "default": False}]}, PUBLISHERS)
    assert _state(rows, "instagram", "cybesis")["state"] == "publishing"
    miz = _state(rows, "instagram", "miztizm")
    assert miz["state"] == "connectable" and "Business account" in miz["next_step"]


def test_platform_without_publisher_is_count_only_and_x_aliases_twitter():
    rows = plan_rows([_acc("tiktok", "@sch8ma", "schema"), _acc("x", "cybesis", "cybesis")],
                     {}, PUBLISHERS)
    assert _state(rows, "tiktok", "@sch8ma")["state"] == "count-only"
    x = _state(rows, "x", "cybesis")
    assert x["state"] == "connectable" and "connect twitter" in x["next_step"]


def test_dead_rows_are_reported_not_hidden():
    rows = plan_rows([_acc("youtube", "@miztizme", "miztizm", status="dead")], {}, PUBLISHERS)
    assert rows[0]["state"] == "dead"


def test_telegram_rows_are_bot_publishing():
    rows = plan_rows([_acc("telegram", "sch8ma", "schema")], {}, PUBLISHERS)
    assert rows[0]["state"] == "publishing" and "channel admin" in rows[0]["next_step"]
