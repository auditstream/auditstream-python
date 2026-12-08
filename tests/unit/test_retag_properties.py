"""Hypothesis properties of `tag_sql`, `retag_sql` and `outgoing` (DESIGN 2.4 step 5 and 7).

Statements are built from SQL tokens and a trailing run of comments, including adversarial
ones: tags for another actor in string literals, `E'…'` strings, dollar quotes, quoted
identifiers, nested comments, `--` comments and look-alike comments; malformed, duplicate and
merged tags; a final comment right after `*`. Every generated statement is well formed (every
string and comment closes), so its trailing run is what PostgreSQL's lexer sees.
"""

from __future__ import annotations

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from auditstream import Scope, UnsupportedQueryError
from auditstream._lexer import scan_tail
from auditstream.transport import decode_sql, is_tagged, outgoing, retag_sql, tag_sql
from tests.support.tags import auditstream_keys, run_pairs

A = Scope.build({"type": "user", "id": "alice"})
B = Scope.build({"type": "user", "id": "bob", "tenant": "t"})
TAG_A = f"auditstream='{A.encoded}'"
TAG_B = f"auditstream='{B.encoded}'"

PROPERTIES = settings(max_examples=300, deadline=None)

#: Text that looks like a tag or like the end of a construct, used inside literals.
_BAIT = st.sampled_from(
    [
        "",
        "x",
        f"/*{TAG_B}*/",
        f"*/ /*{TAG_B}*/",
        "-- ",
        "auditstream=",
        f"{TAG_B}",
        "/*",
        "*/",
        ";",
        "\n",
        "$",
        '"',
    ]
)


def _quote_content(forbidden: str) -> st.SearchStrategy[str]:
    return st.lists(_BAIT, max_size=3).map("".join).map(lambda text: text.replace(forbidden, ""))


_IDENTIFIER = st.sampled_from(
    ["SELECT", "UPDATE", "invoice", "SET", "status", "WHERE", "id", "RETURNING", "x1", "e"]
)
_SIMPLE = st.sampled_from(["1", "42", "$1", "$2", "%s", "%(name)s", "*", ",", "(", ")", "="])
_STRING = _quote_content("'").map(lambda text: f"'{text}'")
_DOUBLED_QUOTES = _quote_content("'").map(lambda text: f"'{text}''{text}'")
_E_STRING = _quote_content("'").map(lambda text: f" E'\\'{text.replace(chr(92), '')}\\''")
_DOLLAR = st.tuples(st.sampled_from(["", "q", "tag_1"]), _quote_content("$")).map(
    lambda pair: f" ${pair[0]}${pair[1]}${pair[0]}$"
)
_QUOTED_IDENT = _quote_content('"').map(lambda text: f'"{text}"')
_TOKEN = st.one_of(
    _IDENTIFIER, _SIMPLE, _STRING, _DOUBLED_QUOTES, _E_STRING, _DOLLAR, _QUOTED_IDENT
)


def _comment_safe(text: str) -> str:
    return text.replace("/*", "").replace("*/", "").replace("/", "")


_PAIR = st.sampled_from(
    [
        TAG_A,
        TAG_B,
        "auditstream='!!!'",
        "auditstream=''",
        "traceparent='00-ab-cd-01'",
        "route='a\\'b'",
        "db.driver='psycopg'",
        "route='x,auditstream='",
    ]
)
_SQLCOMMENTER = st.lists(_PAIR, min_size=1, max_size=3).map(
    lambda pairs: "/*" + ",".join(pairs) + "*/"
)
_FREE_COMMENT = st.sampled_from(
    [
        "/**/",
        "/* note */",
        f"/* {TAG_B} */",
        f"/*route='/a',{TAG_B}*/",
        f"/* outer /*{TAG_B}*/ */",
        f"/*note: {TAG_B}*/",
    ]
)
_LINE_COMMENT = st.tuples(_quote_content("\n"), st.sampled_from(["\n", "\r\n", "\r"])).map(
    lambda pair: f"-- {pair[0].replace(chr(13), '')}{pair[1]}"
)
_BLANK = st.sampled_from(["", " ", "  ", "\n", "\t", "\x0b", "\x0c", ";", " ;\n"])
_TRAILING_ELEMENT = st.one_of(_SQLCOMMENTER, _FREE_COMMENT, _LINE_COMMENT)
_FINAL_LINE_COMMENT = _quote_content("\n").map(lambda text: "-- " + text.replace("\r", ""))


@st.composite
def statements(draw: st.DrawFn) -> tuple[str, str]:
    """`(body, sql)`: `body` ends with the statement's last SQL token; `sql` adds a trailing
    run of comments, whitespace and `;`, and maybe a final unterminated `--` comment."""
    tokens = draw(st.lists(_TOKEN, min_size=1, max_size=8))
    body = ""
    for token in tokens:
        body += token if not body else draw(st.sampled_from([" ", "\n"])) + token
    if draw(st.booleans()):
        # Comments between tokens are not part of the trailing run.
        body = f"{body} {draw(_SQLCOMMENTER)} 1"
    tail = ""
    for element in draw(st.lists(_TRAILING_ELEMENT, max_size=4)):
        tail += draw(_BLANK) + element
    # Often enough, a final tag that may be sent unchanged for one of the scopes.
    tail += draw(st.sampled_from(["", "", f" /*{TAG_A}*/", f"\n/*{TAG_B}*/"]))
    tail += draw(_BLANK)
    if draw(st.booleans()):
        tail += " " + draw(_FINAL_LINE_COMMENT)
    return body, body + tail


def records(sql: str, scope: Scope) -> bool:
    decoded = decode_sql(sql)
    return decoded.actor_source == "comment" and decoded.actor == scope.actor.to_dict()


def other_pairs(sql: str) -> list[str]:
    return [pair for pair in run_pairs(sql) if not pair.startswith("auditstream='")]


@PROPERTIES
@given(statements(), st.sampled_from([A, B]))
def test_retag_postcondition(statement: tuple[str, str], scope: Scope) -> None:
    body, sql = statement
    out = retag_sql(sql, scope)
    assert records(out, scope)
    assert auditstream_keys(out) == 1
    assert retag_sql(out, scope) == out
    # Text up to the last SQL token stays; only the trailing run changes, and it keeps every
    # pair other than `auditstream`, in order.
    assert out.startswith(body)
    assert other_pairs(out) == other_pairs(sql)


@PROPERTIES
@given(statements(), st.sampled_from([A, B]))
# The scope's tag followed by another comment: the last-element guard of `retag_sql` (F-003).
@example(("SELECT 1", f"SELECT 1 /*{TAG_A}*/ /*free text*/"), A)
def test_retag_sends_unchanged_only_what_readers_record_for_the_scope(
    statement: tuple[str, str], scope: Scope
) -> None:
    _, sql = statement
    if retag_sql(sql, scope) == sql:
        assert records(sql, scope)
        assert auditstream_keys(sql) == 1


@PROPERTIES
@given(statements())
def test_nested_scope_replaces_the_outer_tag(statement: tuple[str, str]) -> None:
    _, sql = statement
    out = retag_sql(retag_sql(sql, A), B)
    assert records(out, B)
    assert auditstream_keys(out) == 1


@PROPERTIES
@given(statements(), st.sampled_from([A, B, None]))
def test_outgoing_is_idempotent(statement: tuple[str, str], scope: Scope | None) -> None:
    _, sql = statement
    first = outgoing(sql, scope)
    assert outgoing(first.text, scope) == first
    if scope is None:
        assert first.text == sql
        assert first.may_prepare is ("auditstream=" not in sql)
    else:
        assert first.may_prepare is False


@PROPERTIES
@given(statements())
def test_tag_sql_keeps_a_tag_or_appends_one(statement: tuple[str, str]) -> None:
    _, sql = statement
    out = tag_sql(sql, A)
    if out == sql:
        assert is_tagged(sql)
    else:
        assert out.startswith(sql)
        assert records(out, A)
    assert tag_sql(out, A) == out


@PROPERTIES
@given(st.text(), st.booleans())
def test_retag_of_any_text_ends_with_the_scope_tag(sql: str, standard: bool) -> None:
    # Any text, malformed or not: readers record the scope's actor. The one refusal is text
    # that ends inside a quoted token, where a tag's quote could close a string (F-004).
    if scan_tail(sql, standard_conforming_strings=standard).ends_in_quote:
        with pytest.raises(UnsupportedQueryError):
            retag_sql(sql, A, standard_conforming_strings=standard)
        return
    out = retag_sql(sql, A, standard_conforming_strings=standard)
    assert records(out, A)
    assert outgoing(sql, A, standard_conforming_strings=standard).text == out
