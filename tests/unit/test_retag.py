"""`tag_sql`, `retag_sql` and `outgoing` (DESIGN 2.4).

The `retag_sql` cases are those of the TypeScript SDK's `retag.test.ts`, with the same inputs
and expected texts, plus the cases of DESIGN 2.4 that the TypeScript tests leave out (the
4,096-character window, `standard_conforming_strings`, a tag inside a final `--` comment).
"""

from __future__ import annotations

from typing import Any

import pytest

from auditstream import Scope, UnsupportedQueryError, audit
from auditstream.transport import Outgoing, decode_sql, outgoing, retag_sql, tag_sql
from tests.support.tags import auditstream_keys, run_pairs

A = Scope.build({"type": "user", "id": "alice"})
B = Scope.build({"type": "user", "id": "bob"})
ENC_A = A.encoded
ENC_B = B.encoded
TP = "/*traceparent='00-ab-cd-01'*/"
UPDATE = "UPDATE invoice SET status = 'paid' WHERE id = 1 RETURNING *"


def count_markers(sql: str) -> int:
    return sql.count("auditstream='")


def records(sql: str, scope: Scope) -> bool:
    """Readers record the actor of `scope` for `sql`."""
    decoded = decode_sql(sql)
    return decoded.actor_source == "comment" and decoded.actor == scope.actor.to_dict()


def check_retagged(sql: str, scope: Scope = B) -> str:
    """`retag_sql` and the postcondition of DESIGN 2.4 step 5."""
    out = retag_sql(sql, scope)
    assert records(out, scope), out
    assert auditstream_keys(out) == 1, out
    assert retag_sql(out, scope) == out
    return out


# tag_sql


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT 1", f"SELECT 1 /*auditstream='{ENC_A}'*/"),
        ("SELECT 1;", f"SELECT 1; /*auditstream='{ENC_A}'*/"),
        ("SELECT 1 -- note", f"SELECT 1 -- note\n/*auditstream='{ENC_A}'*/"),
        ("SELECT 1 -- note\n", f"SELECT 1 -- note\n /*auditstream='{ENC_A}'*/"),
        (f"SELECT 1 {TP}", f"SELECT 1 {TP} /*auditstream='{ENC_A}'*/"),
        ("", f" /*auditstream='{ENC_A}'*/"),
    ],
)
def test_tag_sql_appends(sql: str, expected: str) -> None:
    assert tag_sql(sql, A) == expected
    assert records(expected, A)


def test_tag_sql_without_scope_returns_the_text() -> None:
    assert tag_sql("SELECT 1") == "SELECT 1"
    assert tag_sql("SELECT 1", None) == "SELECT 1"


def test_tag_sql_defaults_to_the_current_scope() -> None:
    with audit.scope(A.actor):
        assert tag_sql("SELECT 1") == f"SELECT 1 {A.comment}"
        assert tag_sql("SELECT 1", B) == f"SELECT 1 {B.comment}"


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT 1 /*auditstream='{ENC_B}'*/",
        f"SELECT 1 /*traceparent='t',auditstream='{ENC_B}'*/;\n",
        f"SELECT 1 /*route='a\\'b',auditstream='{ENC_B}'*/",
        f"SELECT 1\n/*auditstream='{ENC_B}'*/",
    ],
)
def test_tag_sql_keeps_an_existing_tag(sql: str) -> None:
    assert tag_sql(sql, A) == sql


@pytest.mark.parametrize(
    "sql",
    [
        # A tag that readers do not extract, or that is not the statement's last element.
        f"{UPDATE}/*auditstream='{ENC_B}'*/",
        f"SELECT 1 /*auditstream='{ENC_B}'*/ -- note",
        f"SELECT 1 /*auditstream='{ENC_B}'*/ -- note\n",
        f"SELECT 1 /* auditstream='{ENC_B}' */",
        f"SELECT 1 /*route='/a',auditstream='{ENC_B}'*/",
        f"SELECT /*auditstream='{ENC_B}'*/ 1",
        f"SELECT '/*auditstream=''{ENC_B}''*/'",
        f"SELECT $$ /*auditstream='{ENC_B}'*/ $$",
        "SELECT 1 /*auditstream='!!!'*/",
        f"SELECT 1 /*auditstream='{ENC_B}',auditstream='{ENC_B}'*/",
        # Inside a final `--` comment the engine's reader still reads B (see `decode_sql`), but
        # the spec says a `--` comment does not suppress tagging: the tag goes after `\n`.
        f"SELECT 1 -- /*auditstream='{ENC_B}'*/",
    ],
)
def test_tag_sql_tags_what_readers_would_not_record_from_the_end(sql: str) -> None:
    out = tag_sql(sql, A)
    assert out.startswith(sql)
    assert out != sql
    assert records(out, A)


# retag_sql, as the TypeScript SDK's retag.test.ts


@pytest.mark.parametrize(
    "sql", ["SELECT 1", "SELECT 1;", "SELECT 1 -- note", f"SELECT 1 {TP}", "SELECT 1 -- a\n-- b"]
)
def test_retag_tags_untagged_sql_like_tag_sql(sql: str) -> None:
    assert retag_sql(sql, B) == tag_sql(sql, B)


@pytest.mark.parametrize(
    "sql",
    [
        tag_sql("SELECT 1", B),
        f"SELECT 1 /*traceparent='00-ab-cd-01',auditstream='{ENC_B}'*/;",
        f"SELECT 1 /*route='a\\'b',auditstream='{ENC_B}'*/",
        f"/*auditstream='{ENC_B}'*/",
        f"SELECT 1\n/*auditstream='{ENC_B}'*/",
        f"SELECT 1\t/*auditstream='{ENC_B}'*/ ;\r\n\x0b",
    ],
)
def test_retag_returns_sql_tagged_for_the_scope_unchanged(sql: str) -> None:
    assert retag_sql(sql, B) == sql


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (tag_sql("SELECT 1", A), tag_sql("SELECT 1", B)),
        (tag_sql("SELECT 1;", A), tag_sql("SELECT 1;", B)),
        (tag_sql("SELECT 1 -- note", A), tag_sql("SELECT 1 -- note", B)),
        (
            f"SELECT 1 /*auditstream='{ENC_A}',traceparent='00-ab-cd-01'*/",
            f"SELECT 1 /*traceparent='00-ab-cd-01'*/ /*auditstream='{ENC_B}'*/",
        ),
        (
            f"SELECT 1 /*traceparent='00-ab-cd-01',auditstream='{ENC_A}'*/;",
            f"SELECT 1 /*traceparent='00-ab-cd-01'*/; /*auditstream='{ENC_B}'*/",
        ),
        (
            f"SELECT 1 /*auditstream='{ENC_A}',route='a\\'b'*/",
            f"SELECT 1 /*route='a\\'b'*/ /*auditstream='{ENC_B}'*/",
        ),
        (
            f"SELECT 1 /*auditstream='{ENC_A}'*/ /*traceparent='t',auditstream='{ENC_A}'*/;",
            f"SELECT 1 /*traceparent='t'*/; /*auditstream='{ENC_B}'*/",
        ),
    ],
)
def test_retag_replaces_another_actor_and_keeps_other_pairs(sql: str, expected: str) -> None:
    assert check_retagged(sql) == expected


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            f"UPDATE invoice SET status = 'paid' -- note\n/*auditstream='{ENC_A}'*/ {TP}",
            f"UPDATE invoice SET status = 'paid' -- note\n{TP} /*auditstream='{ENC_B}'*/",
        ),
        (
            f"SELECT 1 -- note\r\n/*auditstream='{ENC_A}'*/ {TP}",
            f"SELECT 1 -- note\r\n{TP} /*auditstream='{ENC_B}'*/",
        ),
        (
            f"SELECT 1 -- note\n  /*auditstream='{ENC_A}'*/ {TP}",
            f"SELECT 1 -- note\n{TP} /*auditstream='{ENC_B}'*/",
        ),
        (
            f"SELECT 1 -- note\n/*auditstream='{ENC_A}'*/;",
            f"SELECT 1 -- note\n; /*auditstream='{ENC_B}'*/",
        ),
        (
            f"SELECT 1 -- note\n/*auditstream='{ENC_A}'*/ -- more",
            f"SELECT 1 -- note\n-- more\n/*auditstream='{ENC_B}'*/",
        ),
        (
            f"SELECT 1 -- note\n/*auditstream='{ENC_A}'*/ /*auditstream='{ENC_A}'*/",
            f"SELECT 1 -- note\n /*auditstream='{ENC_B}'*/",
        ),
    ],
)
def test_retag_keeps_the_line_break_that_ends_a_line_comment(sql: str, expected: str) -> None:
    assert check_retagged(sql) == expected


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'auditstream=''x''' AS note",
        f"UPDATE invoice SET note = '/*auditstream=''{ENC_A}''*/' WHERE id = 1",
        f"INSERT INTO invoice (note) VALUES ('/*auditstream=''{ENC_A}''*/');",
        f"SELECT $$ /*auditstream='{ENC_A}'*/ $$ AS q",
        "SELECT 1 -- earlier line\n, 'auditstream=''x''' AS note",
        "SELECT 'a--b', 'auditstream=''x''' AS note",
    ],
)
def test_retag_tags_like_tag_sql_when_no_comment_follows_the_last_token(sql: str) -> None:
    assert check_retagged(sql) == tag_sql(sql, B)


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            f"SELECT 1 /*auditstream='{ENC_A}'*/ -- note\n",
            f"SELECT 1 -- note\n /*auditstream='{ENC_B}'*/",
        ),
        (
            f"SELECT 1 /*auditstream='{ENC_A}'*/ -- note\n;",
            f"SELECT 1 -- note\n; /*auditstream='{ENC_B}'*/",
        ),
        (
            f"SELECT 1 /*auditstream='{ENC_A}'*/\n-- note\r\n",
            f"SELECT 1\n-- note\r\n /*auditstream='{ENC_B}'*/",
        ),
        # The active tag itself, followed by a `--` comment, is not the final element.
        (
            f"SELECT 1 /*auditstream='{ENC_B}'*/ -- x",
            f"SELECT 1 -- x\n/*auditstream='{ENC_B}'*/",
        ),
    ],
)
def test_retag_removes_a_tag_followed_by_a_line_comment(sql: str, expected: str) -> None:
    assert check_retagged(sql) == expected


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # Readers skip a comment whose `/*` directly follows `*`, even with the active tag.
        (f"{UPDATE}/*auditstream='{ENC_B}'*/", f"{UPDATE} /*auditstream='{ENC_B}'*/"),
        (f"{UPDATE}/*auditstream='{ENC_A}'*/", f"{UPDATE} /*auditstream='{ENC_B}'*/"),
        (
            f"{UPDATE}/*traceparent='00-ab-cd-01',auditstream='{ENC_B}'*/",
            f"{UPDATE}/*traceparent='00-ab-cd-01'*/ /*auditstream='{ENC_B}'*/",
        ),
        (f"SELECT 1/*auditstream='{ENC_B}'*/;", f"SELECT 1; /*auditstream='{ENC_B}'*/"),
    ],
)
def test_retag_replaces_a_final_tag_that_does_not_follow_whitespace(
    sql: str, expected: str
) -> None:
    assert check_retagged(sql) == expected


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 /*auditstream='!!!'*/",
        f"SELECT 1 /*auditstream='{ENC_B}',auditstream='{ENC_A}'*/",
        f"SELECT 1 /*auditstream='{ENC_A}'*/ /*auditstream='{ENC_B}'*/",
        f"SELECT 1 /*auditstream='{ENC_B}'*/ /*auditstream='{ENC_A}'*/",
        f"SELECT 1 /*auditstream='{ENC_B}'*/ /*auditstream='{ENC_B}'*/",
        f"SELECT 1 /*auditstream='{ENC_A}'*/ -- note",
        "SELECT 1 /*auditstream=''*/",
        f"SELECT 1 /*auditstream='{ENC_A}'*/ /*free text*/",
    ],
)
def test_retag_removes_invalid_duplicate_and_earlier_keys(sql: str) -> None:
    check_retagged(sql)
    assert count_markers(retag_sql(sql, B)) == 1


@pytest.mark.parametrize(
    "after", ["/*free text*/", "/**/", "/* note */;", "\n/* note */;", TP], ids=repr
)
def test_retag_replaces_the_scope_tag_when_another_comment_follows(after: str) -> None:
    # The scope's own tag may go out unchanged only as the final comment of the run: readers
    # extract `after` here and would record no actor (spec/transport.md, "Statements that
    # already carry a tag"). Inside scope A, only the last-element guard of `retag_sql`
    # decides this case (F-003).
    sql = f"SELECT 1 {A.comment} {after}"
    out = check_retagged(sql, A)
    assert out != sql
    assert out.endswith(A.comment)


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT 1 /* auditstream='{ENC_A}' */",
        f"SELECT 1 /*note: auditstream='{ENC_A}'*/",
        f"SELECT 1 /*route='/a',auditstream='{ENC_A}'*/",
        f"SELECT /*auditstream='{ENC_A}'*/ 1",
        f"SELECT '/*auditstream=''{ENC_A}''*/'",
        f"SELECT \"/*auditstream='{ENC_A}'*/\"",
        f"SELECT E'\\'/*auditstream=\\'{ENC_A}\\'*/'",
        f"SELECT 1 /* outer /*auditstream='{ENC_A}'*/ */",
    ],
)
def test_retag_leaves_look_alike_mid_statement_and_quoted_text(sql: str) -> None:
    assert check_retagged(sql) == tag_sql(sql, B)


def test_retag_after_a_tag_inside_a_final_line_comment() -> None:
    # The engine's reader reads A here (`decode_sql` agrees); the appended tag supersedes it.
    sql = f"SELECT 1 -- /*auditstream='{ENC_A}'*/"
    assert records(sql, A)
    assert check_retagged(sql) == f"{sql}\n/*auditstream='{ENC_B}'*/"


def test_retag_keeps_a_tag_before_the_window_and_tags_the_end() -> None:
    # "Pairs outside the 4,096-character tail … MAY stay": readers never extract them.
    early = f"SELECT 1 /*auditstream='{ENC_A}'*/"
    sql = early + " " * 5000 + f"/*traceparent='t'*/ /*auditstream='{ENC_A}'*/"
    out = check_retagged(sql)
    assert out.endswith(f"/*traceparent='t'*/ /*auditstream='{ENC_B}'*/")


def test_retag_replaces_the_active_tag_when_its_comment_starts_before_the_window() -> None:
    padding = "x" * 4200
    sql = f"SELECT 1 /*traceparent='{padding}',auditstream='{ENC_B}'*/"
    out = check_retagged(sql)
    assert out == f"SELECT 1 /*traceparent='{padding}'*/ /*auditstream='{ENC_B}'*/"


def test_retag_with_standard_conforming_strings_off() -> None:
    # With the setting off, `\'` escapes the quote: `'it\'s'` is one string, and the comment
    # after it ends the statement.
    sql = f"SELECT 'it\\'s' /*auditstream='{ENC_A}'*/"
    off = retag_sql(sql, B, standard_conforming_strings=False)
    assert off == f"SELECT 'it\\'s' /*auditstream='{ENC_B}'*/"
    # With it on, `'it\'` is the string and `'*/` opens one that never closes: refused, since
    # the quote of an appended tag would close it (F-004).
    with pytest.raises(UnsupportedQueryError):
        retag_sql(sql, B)


def test_tag_sql_passes_standard_conforming_strings() -> None:
    sql = f"SELECT 'a\\'' {B.comment}"
    # On: `'a\'` is the string and `' /*…` never closes, so no tag is appended (F-004).
    with pytest.raises(UnsupportedQueryError):
        tag_sql(sql, A)
    # Off: `'a\''` is one string, B's tag is the final comment and is kept.
    assert tag_sql(sql, A, standard_conforming_strings=False) == sql


def test_retag_passes_standard_conforming_strings_after_tag_removal() -> None:
    # After B's tag is removed, the text must end in a `--` comment (on) or not: a wrong
    # setting would put the tag after a space inside the comment, or a line break too many.
    sql = f"SELECT '\\' --\n{B.comment}"
    assert retag_sql(sql, A) == f"SELECT '\\' --\n{A.comment}"
    sql = f"SELECT 'a\\'' --\n{B.comment}"
    off = retag_sql(sql, A, standard_conforming_strings=False)
    assert off == f"SELECT 'a\\'' --\n{A.comment}"


def test_retag_removes_a_tag_after_an_escaped_pair() -> None:
    # `\'` does not close the value of `a`: the pair stays and B's pair goes (F-071).
    sql = f"SELECT 1 /*a='\\'',auditstream='{ENC_B}'*/"
    assert check_retagged(sql, A) == f"SELECT 1 /*a='\\''*/ {A.comment}"


@pytest.mark.parametrize(
    ("after", "expected"),
    [(" ", f"  {A.comment}"), ("\n", f"\n {A.comment}")],
    ids=["space", "line-feed"],
)
def test_retag_removes_a_tag_at_the_start_of_the_text(after: str, expected: str) -> None:
    assert check_retagged(B.comment + after, A) == expected


def test_retag_removes_a_duplicate_tag_followed_only_by_whitespace() -> None:
    sql = f"\r {A.comment}\r{A.comment}"
    assert check_retagged(sql, A) == f"\r {A.comment}"


def test_retag_keeps_pairs_byte_for_byte() -> None:
    pairs = "db.driver='psycopg%3A3',route='%2Fa',traceparent='00-ab-cd-01'"
    sql = f"SELECT 1 /*{pairs},auditstream='{ENC_A}'*/"
    out = check_retagged(sql)
    assert run_pairs(out) == [*pairs.split(","), f"auditstream='{ENC_B}'"]


# outgoing


def test_outgoing_inside_a_scope_is_never_prepared() -> None:
    assert outgoing("SELECT 1", B) == Outgoing(f"SELECT 1 /*auditstream='{ENC_B}'*/", False)
    tagged = tag_sql("SELECT 1", B)
    assert outgoing(tagged, B) == Outgoing(tagged, False)


@pytest.mark.parametrize(
    ("sql", "may_prepare"),
    [
        ("SELECT 1", True),
        (f"SELECT 1 {TP}", True),
        (tag_sql("SELECT 1", A), False),
        ("SELECT 'auditstream=x'", False),
        ("SELECT 1 /*auditstream='!!!'*/", False),
    ],
)
def test_outgoing_outside_a_scope_sends_the_text_unchanged(sql: str, may_prepare: bool) -> None:
    assert outgoing(sql, None) == Outgoing(sql, may_prepare)


def test_outgoing_passes_standard_conforming_strings() -> None:
    sql = f"SELECT 'it\\'s' /*auditstream='{ENC_A}'*/"
    off = outgoing(sql, B, standard_conforming_strings=False)
    assert off.text == retag_sql(sql, B, standard_conforming_strings=False)
    with pytest.raises(UnsupportedQueryError):
        outgoing(sql, B)


# F-004 (audit proof): a statement that ends inside an unterminated single-quoted string. The
# first quote of an appended tag would close that string, and the base64url value of this actor
# holds `--`, which would turn the tag's closing `'*/` into a line comment, so the text would
# parse. The SDK must not append there: it raises, as PostgreSQL rejects the text outside a scope.
F004_SCOPE = Scope.build({"type": "user", "id": "s\ufffd"})


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'abc",
        "INSERT INTO note (body) SELECT 'abc",
        "SELECT E'abc\\'",
        "SELECT 1 /*c='1'*/ 'abc",
        f"SELECT 'abc {A.comment}",
        'SELECT "abc',
        "SELECT $$abc",
    ],
)
@pytest.mark.parametrize("fn", [retag_sql, tag_sql], ids=["retag_sql", "tag_sql"])
def test_f004_no_tag_appended_inside_an_unterminated_string(fn: Any, sql: str) -> None:
    assert "--" in F004_SCOPE.encoded
    with pytest.raises(UnsupportedQueryError, match="never closes"):
        fn(sql, F004_SCOPE)
    with pytest.raises(UnsupportedQueryError):
        outgoing(sql, F004_SCOPE)
    with audit.scope(F004_SCOPE.actor), pytest.raises(UnsupportedQueryError):
        tag_sql(sql)
    # Outside a scope the text goes out as it is, and PostgreSQL rejects it.
    assert tag_sql(sql) == sql
    assert outgoing(sql, None).text == sql
