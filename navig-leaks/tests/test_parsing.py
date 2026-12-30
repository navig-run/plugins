"""Detection, decoding, parsing, normalization, classification — the correctness core.

The cases here are the ones that produce SILENT WRONG ANSWERS: a CP1251 file decoded as
UTF-8, a SQL dump that imports zero rows, a `passport` column classified as a password,
prose promoted to an identity. Each has a test that fails loudly if it comes back.
"""

from __future__ import annotations

import pytest

from navig_leaks import classify, decode, fields, normalize, sniff
from navig_leaks.parse import iter_rows

# ── encoding ───────────────────────────────────────────────────────────────


def test_utf8_is_detected_and_decoded():
    raw = "иван@example.ru:Пароль1\nольга@example.ru:Пароль2\n".encode()
    choice = decode.detect(raw)
    assert choice.encoding == "utf-8"
    assert choice.confidence >= 0.9
    assert "Пароль1" in decode.decode_bytes(raw, choice.encoding)


def test_cp1251_is_detected_not_mangled():
    raw = "иван@example.ru:Пароль1\nольга@example.ru:Пароль2\n".encode("cp1251")
    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8")                       # what a naive reader would do
    choice = decode.detect(raw)
    assert choice.encoding == "cp1251", choice.evidence
    text = decode.decode_bytes(raw, choice.encoding)
    assert "Пароль1" in text
    assert "\ufffd" not in text, "replacement characters would break every fingerprint"


def test_bom_is_honoured():
    raw = b"\xef\xbb\xbfalice@example.com:pw\n"
    choice = decode.detect(raw)
    assert choice.encoding == "utf-8-sig"
    assert not decode.decode_bytes(raw, choice.encoding).startswith("\ufeff")


def test_ascii_and_empty_are_not_guessed_wildly():
    assert decode.detect(b"alice@example.com:pw\n").encoding in {"utf-8", "ascii"}
    assert decode.detect(b"").encoding == "utf-8"


# ── format detection ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("alice@example.com:pw1\nbob@example.com:pw2\ncarol@example.com:pw3\n", "colon_pairs"),
        ('{"email":"a@example.com","password":"x"}\n{"email":"b@example.com"}\n', "jsonl"),
        ("INSERT INTO t (a,b) VALUES (1,'x');\nINSERT INTO t (a,b) VALUES (2,'y');\n", "sql"),
        ("email,password\na@example.com,x\nb@example.com,y\n", "csv"),
        ("email\tpassword\na@example.com\tx\nb@example.com\ty\n", "tsv"),
        ("SOFT: Chrome\nURL: https://x.example/\nUSERNAME: a@example.com\nPASSWORD: z\n", "stealer_log"),
        ("a@example.com\nb@example.com\nc@example.com\n", "email_list"),
        ("a@example.com:5f4dcc3b5aa765d61d8327deb882cf99\nb@example.com:e10adc3949ba59abbe56e057f20f883e\n",
         "colon_pairs"),
    ],
)
def test_format_detection(text: str, expected: str):
    detection = sniff.detect(text, filename="sample.txt")
    assert detection.format == expected, detection.evidence
    assert detection.confidence >= sniff.MIN_CONFIDENCE
    assert detection.evidence, "a classification without evidence cannot be audited"


def test_a_config_file_is_not_mistaken_for_credentials():
    text = "[database]\nhost = db.example.com\nport = 5432\nuser = app\npassword = hunter2\n"
    detection = sniff.detect(text, filename="app.conf")
    assert detection.format in {"kv", "unknown"}, detection.format


def test_prose_clears_no_floor():
    text = (
        "This is a description of the leak.\n"
        "It was posted on a forum and later mirrored.\n"
        "The author is unknown.\n"
    )
    detection = sniff.detect(text, filename="readme.txt")
    assert detection.format == "unknown"


def test_csv_header_detection_uses_synonyms():
    detection = sniff.detect(
        "E-Mail Address,Login,Pass\n a@example.com,u,p\n b@example.com,u2,p2\n",
        filename="x.csv",
    )
    assert detection.format == "csv"
    assert detection.has_header is True


# ── field mapping ──────────────────────────────────────────────────────────


def test_synonyms_map_to_canonical_fields():
    assert fields.map_field("E-Mail Address") == "email"
    assert fields.map_field("user_login") == "username"
    assert fields.map_field("Passwd") == "password"
    assert fields.map_field("Пароль") == "password"
    assert fields.map_field("Логин") == "username"
    assert fields.map_field("hash") == "password_hash"


def test_substring_matching_does_not_invent_fields():
    """The legacy bug: `normalized.includes("pass")` turned `passport` into a password."""
    assert fields.map_field("passport") == "passport"
    assert fields.map_field("passport_number") is not None
    assert fields.map_field("user_agent") is None
    assert fields.map_field("bypass_count") is None


def test_header_row_needs_more_than_one_mapped_cell():
    assert fields.is_header_row(["email", "password"])
    assert not fields.is_header_row(["alice@example.com", "pw"])


# ── parsers ────────────────────────────────────────────────────────────────


def parse(text: str, filename: str = "x.txt"):
    detection = sniff.detect(text, filename=filename)
    return list(iter_rows(text.splitlines(), detection))


def test_sql_dump_imports_every_tuple_of_a_multiline_insert():
    text = (
        "-- dump\n"
        "CREATE TABLE users (id INT, email TEXT, password TEXT);\n"
        "INSERT INTO users (id, email, password) VALUES\n"
        "(1,'a@example.com','pa'),\n"
        "(2,'b@example.com','pb'),\n"
        "(3,'c@example.com','pc');\n"
    )
    rows = parse(text, "dump.sql")
    identities = {row.identity for row in rows}
    assert identities == {"a@example.com", "b@example.com", "c@example.com"}, rows
    assert all(row.password for row in rows)


def test_sql_escaped_quotes_are_preserved():
    text = "INSERT INTO t (name, pass) VALUES ('O\\'Brien','p\\'w');\n"
    rows = list(iter_rows([text], sniff.Detection("sql", 0.9)))
    assert rows and rows[0].password == "p'w"


def test_jsonl_flattens_nested_fields():
    text = '{"user":{"email":"a@example.com","phone":"+15550001111"},"secret":"pw"}\n'
    rows = parse(text, "records.jsonl")
    assert rows[0].identity == "a@example.com"
    assert rows[0].attrs.get("phone") == "+15550001111"


def test_stealer_block_becomes_one_row_per_site():
    text = (
        "SOFT: Chrome\nURL: https://shop.example.org/login\n"
        "USERNAME: a@example.org\nPASSWORD: pw1\n\n"
        "SOFT: Firefox\nURL: https://mail.example.org/\n"
        "USERNAME: b@example.org\nPASSWORD: pw2\n"
    )
    rows = parse(text, "stealer.txt")
    assert len(rows) == 2
    assert {row.identity for row in rows} == {"a@example.org", "b@example.org"}


def test_headerless_two_column_is_identity_then_password():
    rows = parse("a@example.com:pw1\nb@example.com:pw2\n")
    assert [row.identity for row in rows] == ["a@example.com", "b@example.com"]
    assert [row.password for row in rows] == ["pw1", "pw2"]


def test_hash_column_is_detected_as_a_hash_not_a_password():
    rows = parse("a@example.com:5f4dcc3b5aa765d61d8327deb882cf99\n")
    assert rows[0].password is None
    assert rows[0].password_hash == "5f4dcc3b5aa765d61d8327deb882cf99"


def test_malformed_input_is_rejected_not_invented():
    text = "just some prose about nothing\n::::\n{\"broken\": \n" + "a" * 4000 + "\n"
    rows = parse(text, "junk.txt")
    assert all(not row.has_content() for row in rows), [r.identity for r in rows if r.has_content()]


def test_csv_with_both_email_and_login_keeps_the_login_searchable():
    text = "email,login,password\na@example.com,ahandle,pw\n"
    rows = parse(text, "accounts.csv")
    assert rows[0].identity == "a@example.com"
    assert rows[0].attrs.get("field:username") == "ahandle"


# ── normalization ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Alice@Example.COM ", "alice@example.com"),
        ("alice@example.com.", "alice@example.com"),
        ("<alice@example.com>", "alice@example.com"),
    ],
)
def test_email_normalization(raw: str, expected: str):
    assert normalize.normalize_email(raw) == expected


@pytest.mark.parametrize("raw", ["not-an-email", "a@b", "a@@b.com", "@example.com", "a@.com"])
def test_invalid_emails_are_rejected(raw: str):
    assert normalize.normalize_email(raw) is None


def test_domain_normalization_strips_scheme_and_path():
    assert normalize.normalize_domain("https://WWW.Shop.Example.ORG/login?x=1")[0] == "shop.example.org"
    assert normalize.normalize_domain("user@mail.example.com")[0] == "mail.example.com"
    assert normalize.normalize_domain("not a domain") is None


def test_username_rejects_whitespace():
    assert normalize.normalize_username("DOMAIN\\Alice") == "alice"
    assert normalize.normalize_username("just some prose") is None
    assert normalize.normalize_username("") is None


def test_passwords_are_byte_exact_not_case_folded():
    assert normalize.password_bytes("Passw0rd") != normalize.password_bytes("passw0rd")
    assert normalize.password_bytes(" Passw0rd ") == b" Passw0rd "


def test_phone_and_ip_classification():
    assert normalize.normalize_phone("+1 (555) 000-1111") == "+15550001111"
    assert normalize.is_ip("203.0.113.9")
    assert normalize.split_identity("203.0.113.9") == ("other", "203.0.113.9")


# ── hashes and classification ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "algorithm"),
    [
        ("5f4dcc3b5aa765d61d8327deb882cf99", "md5"),
        ("e10adc3949ba59abbe56e057f20f883e", "md5"),
        ("aaf4c61ddcc5e8a2dabede0f3b482cd9aea9434d", "sha1"),
        ("a" * 64, "sha256"),
        ("$2b$12$" + "a" * 53, "bcrypt"),
        ("$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA", "argon2"),
        ("*2470C0C06DEE42FD1618BB99005ADCA2EC9D1E19", "mysql_native"),
    ],
)
def test_hash_formats(value: str, algorithm: str):
    assert classify.detect_hash_format(value)[0] == algorithm


def test_a_plain_password_is_not_a_hash():
    assert classify.detect_hash_format("hunter2bravo")[0] is None
    assert classify.detect_hash_format("Пароль1")[0] is None


def test_data_classes_come_from_the_row():
    classes = classify.data_classes(
        email="a@example.com", username=None, password="pw", password_hash=None,
        domain="example.com", attrs={"phone": "+1555", "passport": "0001"},
    )
    assert {"email", "password", "phone", "passport", "url"} <= set(classes)


def test_source_classification_records_evidence():
    rules = [
        {"name": "combolist", "pattern": r"(?i)combo", "priority": 100,
         "extraction_rules": "{}", "leak_type": "combolist", "source_category": "unknown"},
    ]
    result = classify.classify_source(
        filename="acme_combolist_2023.txt", path_hint="D:/leaks",
        detected_format="colon_pairs", sample_text="иван@example.ru:Пароль1\n", rules=rules,
    )
    assert result.leak_type == "combolist"
    assert result.language == "ru"
    assert result.country_hint == "RU"
    assert result.evidence, "classification must say WHY"


def test_severity_is_arithmetic_not_an_opinion():
    low = classify.severity_for(1, ["username"], 1)
    high = classify.severity_for(1_000_000, ["email", "password", "passport"], 5)
    assert low in {"info", "low"}
    assert high == "critical"
