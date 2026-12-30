"""Dotenv parsing (cross-checked against python-dotenv) and the `vault run` environment."""

from __future__ import annotations

import os

import pytest

from navig_vault.env_file import build_environment, file_refs, parse_env_text
from navig_vault.resolution import ReferenceResolver, ResolutionError

SAMPLE = (
    "# comment\n"
    "export PLAIN=value\n"
    "SPACED = spaced value   # trailing comment\n"
    "HASH=a#b\n"
    "EMPTY=\n"
    "EQ=a=b=c\n"
    "SQ='lit ${HOME} \\'q\\''\n"
    'DQ="tab\\there \\"q\\" \\\\ end"\n'
    'MULTI="line1\nline2"\n'
    "UNI=héllo wörld ✓\n"
    "URL=postgres://u:p@h:5432/db?x=1\n"
)


def _values(text: str) -> dict:
    return {b.key: b.value for b in parse_env_text(text).effective()}


def test_grammar_matches_python_dotenv():
    dotenv = pytest.importorskip("dotenv")
    import io

    ours = _values(SAMPLE)
    theirs = dotenv.dotenv_values(stream=io.StringIO(SAMPLE), interpolate=False)
    assert ours == theirs


def test_a_trailing_escaped_backslash_closes_a_double_quote():
    # python-dotenv's regex reads `\\"` as an escaped quote and loses the value;
    # shells and Compose read it as an escaped backslash, and so does this parser.
    assert _values('A="ends with \\\\"\nB=next\n') == {"A": "ends with \\", "B": "next"}


def test_crlf_bom_and_lf_parse_the_same():
    lf = _values(SAMPLE)
    assert _values("\ufeff" + SAMPLE.replace("\n", "\r\n")) == {
        k: v.replace("\n", "\r\n") if k == "MULTI" else v for k, v in lf.items()
    }


def test_spans_point_at_the_raw_value():
    env = parse_env_text("A=1\nB='two' # c\nC=\"three\"\n")
    for b in env.bindings:
        raw = env.text[b.start:b.end]
        assert raw.strip("'\"") == b.value


def test_errors_and_warnings():
    env = parse_env_text("1BAD=x\nA=1\nA=2\nnoequals\nQ='open\n")
    msgs = [(i.severity, i.message) for i in env.issues]
    assert ("error", "invalid variable name '1BAD'") in msgs
    assert any(s == "warning" and "defined again" in m for s, m in msgs)
    assert any(s == "warning" and "no '='" in m for s, m in msgs)
    assert any(s == "error" and "unterminated" in m for s, m in msgs)
    assert _values("A=1\nA=2\n") == {"A": "2"}, "the last definition wins"


def test_junk_after_a_closing_quote_is_an_error():
    assert parse_env_text("A='x' y\n").errors


# ── references ──────────────────────────────────────────────────────────────


class FakeResolver(ReferenceResolver):
    def __init__(self, values: dict[str, str]) -> None:
        super().__init__(vault=object())
        self.values = values

    def resolve(self, ref):
        from navig_vault.resolution import Resolved
        from navig_vault.refs import parse_ref

        parsed = parse_ref(ref) if isinstance(ref, str) else ref
        if parsed.label not in self.values:
            raise ResolutionError("UNRESOLVED", parsed.uri(), "nothing is stored at this reference")
        return Resolved(parsed, "local", 1, parsed.label, self.values[parsed.label])


def test_reference_forms_and_single_quote_literalness():
    env = parse_env_text(
        "A=vault://openai/api_key\n"
        "B='vault://openai/api_key'\n"
        'C="pre-${VAULT:db/pw}-post"\n'
        "D='${VAULT:db/pw}'\n"
    )
    out = build_environment([env], {}, FakeResolver({"openai/api_key": "K", "db/pw": "P"})).env
    assert out["A"] == "K" and out["B"] == "K", "a whole-value reference works with any quoting"
    assert out["C"] == "pre-P-post"
    assert out["D"] == "${VAULT:db/pw}", "single quotes are literal"
    assert [f.raw for f in file_refs(env)] == ["vault://openai/api_key", "vault://openai/api_key", "${VAULT:db/pw}"]


def test_env_interpolation_follows_python_dotenv():
    env = parse_env_text("A=one\nB=${A}-${MISSING:-dflt}-${HOME_X}\n")
    out = build_environment([env], {"HOME_X": "h"}, FakeResolver({})).env
    assert out["B"] == "one-dflt-h"


def test_precedence_file_wins_unless_no_override_but_references_always_win():
    env = parse_env_text("PORT=3000\nKEY=vault://ci/key\n")
    base = {"PORT": "8080", "KEY": "stale-plaintext", "OTHER": "kept"}
    r = FakeResolver({"ci/key": "fresh"})
    over = build_environment([env], base, r)
    assert over.env["PORT"] == "3000" and over.env["KEY"] == "fresh" and over.env["OTHER"] == "kept"
    assert any("KEY" in w for w in over.warnings), "a replaced inherited value is named"
    keep = build_environment([env], base, r, override=False)
    assert keep.env["PORT"] == "8080", "--no-override keeps inherited ordinary values"
    assert keep.env["KEY"] == "fresh", "…but never lets plaintext shadow an explicit reference"


def test_later_files_win():
    a = parse_env_text("X=1\nY=a\n")
    b = parse_env_text("X=2\n")
    assert build_environment([a, b], {}, FakeResolver({})).env == {"X": "2", "Y": "a"}


def test_an_unresolvable_reference_raises():
    env = parse_env_text("K=vault://nope/x\n")
    with pytest.raises(ResolutionError):
        build_environment([env], {}, FakeResolver({}))


@pytest.mark.skipif(os.name != "nt", reason="Windows environment keys are case-insensitive")
def test_windows_keys_match_case_insensitively():
    env = parse_env_text("Path=C:\\x\n")
    out = build_environment([env], {"PATH": "old"}, FakeResolver({})).env
    assert [k for k in out if k.upper() == "PATH"] == ["Path"] and out["Path"] == "C:\\x"
