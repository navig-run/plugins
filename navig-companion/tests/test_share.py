"""Share intent parsing and contact resolution (no network)."""

from navig_companion import share


def test_parse_english_song():
    assert share.parse_intent("Send this song to Yannick") == ("song", "Yannick")


def test_parse_english_file():
    assert share.parse_intent("send this file to mom") == ("file", "mom")


def test_parse_french():
    assert share.parse_intent("envoie cette chanson à Yannick") == ("song", "Yannick")


def test_parse_russian():
    assert share.parse_intent("отправь эту песню для Yannick") == ("song", "Yannick")


def test_parse_ignores_via_suffix():
    kind, tag = share.parse_intent("send this song to yannick via telegram")
    assert kind == "song"
    assert tag == "yannick"


def test_parse_without_tag():
    kind, tag = share.parse_intent("send this song somewhere")
    assert tag is None


def test_resolve_by_tag_and_name():
    contacts = {
        "yannick": share.Contact(tag="yannick", name="Yannick Bernhardt", channels={"telegram": "1"}),
        "mom": share.Contact(tag="mom", name="Maman", channels={"telegram": "2"}),
    }
    assert share.resolve("Yannick", contacts).tag == "yannick"
    assert share.resolve("maman", contacts).tag == "mom"
    assert share.resolve("nobody", contacts) is None


def test_spoken_summary():
    contact = share.Contact(tag="yannick", name="Yannick", channels={"telegram": "1"})
    payload = share.Payload(kind="song", title="Nightcall", artist="Kavinsky")
    results = [share.SendResult("telegram", True, "ok")]
    assert share.spoken_summary(contact, payload, results) == "Sent Nightcall by Kavinsky to Yannick via telegram."


def test_spoken_summary_failure():
    contact = share.Contact(tag="yannick", name="Yannick", channels={})
    payload = share.Payload(kind="url", url="https://example.com")
    results = [share.SendResult("none", False, "Yannick has no channels yet")]
    assert "couldn't send" in share.spoken_summary(contact, payload, results)
