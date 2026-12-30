"""Query language: operators, bounds, and the injection surface.

Every assertion here is about behaviour an attacker or a typo can reach: an unbalanced
parenthesis, a 2048-character term, a leading wildcard, a quote inside a value.
"""

from __future__ import annotations

import pytest

from navig_leaks import query, search
from navig_leaks.errors import QueryError


def test_and_or_not_and_parentheses():
    node = query.parse("email:a@example.com AND (domain:example.org OR NOT username:bob)")
    compiled = query.Compiler(b"k" * 32).compile(node)
    assert "OR" in compiled.where_sql and "NOT" in compiled.where_sql
    assert compiled.params, "every predicate must bind a parameter"


def test_implicit_and_between_terms():
    compiled = query.Compiler(b"k" * 32).compile(query.parse("domain:example.org country:RU"))
    assert " AND " in compiled.where_sql


def test_quoted_phrase_is_a_metadata_term():
    compiled = query.Compiler(b"k" * 32).compile(query.parse('"acme combolist"'))
    assert "sources_fts MATCH" in compiled.where_sql
    assert compiled.params[-1] == '"acme combolist"'


def test_unbalanced_parenthesis_is_refused():
    with pytest.raises(QueryError):
        query.parse("(email:a@example.com")


def test_depth_is_bounded():
    deep = "(" * 40 + "email:a@example.com" + ")" * 40
    with pytest.raises(QueryError):
        query.parse(deep)


def test_term_count_is_bounded():
    text = " ".join(f"email:user{i}@example.com" for i in range(query.MAX_TERMS + 5))
    with pytest.raises(QueryError):
        query.parse(text)


def test_query_length_is_bounded():
    with pytest.raises(QueryError):
        query.parse("a" * (query.MAX_QUERY_CHARS + 1))


def test_control_characters_are_refused():
    with pytest.raises(QueryError):
        query.parse("email:a@example.com\x00")


def test_a_leading_wildcard_is_refused(empty_container):
    with pytest.raises(QueryError):
        query.compile_query(empty_container.search_key, "username:*admin")


def test_password_field_is_refused_not_ignored(empty_container):
    with pytest.raises(QueryError):
        query.compile_query(empty_container.search_key, "password:hunter2")


def test_injection_attempt_stays_a_parameter(empty_container):
    text = "email:a' OR '1'='1"
    # Either the parser refuses it or it becomes a bound value — never SQL.
    try:
        compiled = query.compile_query(empty_container.search_key, text)
    except QueryError:
        return
    assert "OR '1'='1" not in compiled.where_sql
    assert any("'1'='1" in str(value) for value in compiled.params)


def test_sql_metacharacters_survive_as_data(empty_container):
    # A free-text field, so the value reaches the compiler unvalidated — which is exactly
    # where an interpolation bug would show up.
    compiled = query.compile_query(
        empty_container.search_key, 'source:"x; DROP TABLE records; --"'
    )
    assert "DROP" not in compiled.where_sql.upper()
    assert any("drop" in str(value).lower() for value in compiled.params)


def test_a_stray_quote_is_data_not_a_crash(empty_container):
    compiled = query.compile_query(empty_container.search_key, 'email:a@example.com "')
    assert compiled.where_sql


def test_compiled_select_never_selects_secrets(empty_container):
    sql = query.compiled_select("1=1", limit=10, offset=0)
    assert "password_digest" not in sql
    assert "evidence" not in sql
    assert "identity_digest" not in sql


def test_search_returns_masked_identities_by_default(opened):
    result = search.search(opened, "email:alice@example.com")
    assert result.total == 1
    row = result.rows[0]
    assert row["identity"] != "alice@example.com"
    assert row["identity"].endswith("@example.com")
    assert "*" in row["identity"]


def test_reveal_shows_the_identity(opened):
    result = search.search(opened, "email:alice@example.com", reveal=True)
    assert result.rows[0]["identity"] == "alice@example.com"


def test_search_never_returns_a_password(opened):
    result = search.search(opened, "domain:example.org", reveal=True)
    assert result.rows
    for row in result.rows:
        for key, value in row.items():
            assert "password" in key or isinstance(value, (str, int, list, type(None)))
        assert "password_value" not in row
        assert str(row.get("password_class")) in {"plaintext", "md5", "None"}


def test_domain_search_includes_subdomains(opened):
    result = search.search(opened, "domain:example.org", reveal=True)
    domains = {row["domain"] for row in result.rows}
    assert any(domain and domain.endswith("example.org") for domain in domains)
    assert result.total >= 6


def test_has_filter_finds_a_data_class(opened):
    result = search.search(opened, "has:passport", reveal=True)
    assert result.total == 1
    assert "passport" in result.rows[0]["data_classes"]


def test_username_search_finds_a_secondary_login(opened):
    # conftest's accounts.csv carries `E-Mail Address,Login,Pass,Website`: the login is
    # stored as `field:username` because the address wins the record identity.
    result = search.search(opened, "username:glgrace", reveal=True)
    assert result.total == 1
    assert result.rows[0]["identity"] == "grace@example.org"


def test_password_check_is_statistical_not_a_catalogue(opened):
    payload = search.check_password(opened, "Passw0rd!alpha")
    assert payload["present"] is True
    assert payload["records_sharing_it"] >= 1
    assert "identities" not in payload and "usernames" not in payload
    blob = repr(payload)
    assert "@example.com" not in blob, "a password check must not return identities"


def test_a_wrong_password_is_reported_as_absent(opened):
    payload = search.check_password(opened, "definitely-not-in-there")
    assert payload["present"] is False


def test_check_identity_reports_sources_and_limits(opened):
    check = search.check_identity(opened, "alice@example.com")
    assert check.found is True
    assert check.source_count == 3
    assert "password" in check.data_classes
    assert check.limits and "not 'safe anywhere'" in check.limits[0]


def test_check_identity_negative_is_explicit_about_scope(opened):
    check = search.check_identity(opened, "nobody@example.com")
    assert check.found is False
    assert any("local corpus" in limit for limit in check.limits)


def test_audit_stores_no_query_text(opened):
    search.search(opened, "email:alice@example.com")
    rows = opened.con.execute("SELECT query_fingerprint, action FROM audit").fetchall()
    assert rows
    for fingerprint, _action in rows:
        assert isinstance(fingerprint, bytes)
        assert b"alice" not in fingerprint
    raw = opened.con.execute("SELECT COUNT(*) FROM audit WHERE detail LIKE '%alice%'").fetchone()[0]
    assert raw == 0
