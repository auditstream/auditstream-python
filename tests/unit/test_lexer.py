"""The lexical scan of a statement's tail (`auditstream._lexer`, DESIGN 2.2).

A comment-like text inside a string literal, an `E'…'` string, a dollar-quoted string, a quoted
identifier or a `--` comment is never a comment ("Comment placement and grammar" of
`spec/transport.md`: encoders inspect trailing block comments lexically).
"""

from __future__ import annotations

import pytest

from auditstream._lexer import (
    TAIL_WINDOW,
    CommentSpan,
    has_marker,
    in_tail_window,
    may_end_in_quote,
    may_end_with_run,
    scan_tail,
)

TAG = "/*auditstream='eyJ0eXBlIjoidXNlciIsImlkIjoidXNyXzQyIn0'*/"


def bodies(sql: str, *, standard_conforming_strings: bool = True) -> list[str]:
    """The bodies of the comment run after the last token."""
    info = scan_tail(sql, standard_conforming_strings=standard_conforming_strings)
    return [span.body(sql) for span in info.run]


# Whitespace and `;`


def test_no_comment() -> None:
    assert scan_tail("SELECT 1") == ([], False, False, False)
    assert scan_tail("") == ([], False, False, False)


def test_a_trailing_comment_and_its_span() -> None:
    sql = "SELECT 1 /*a='1'*/"
    info = scan_tail(sql)
    assert info.run == [CommentSpan(9, len(sql), closed=True, slash_free=True)]
    assert info.run[0].body(sql) == "a='1'"
    assert info.ends_with_block
    assert not info.ends_in_line_comment


@pytest.mark.parametrize("blank", [" ", "\t", "\n", "\r", "\f", "\v", ";", " ;\r\n\v;\f "])
def test_whitespace_and_semicolons_keep_the_run(blank: str) -> None:
    sql = f"SELECT 1{blank}/*a='1'*/{blank}/*b='2'*/{blank}"
    assert bodies(sql) == ["a='1'", "b='2'"]
    assert scan_tail(sql).ends_with_block


def test_non_ascii_space_is_a_token() -> None:
    # PostgreSQL lexes U+00A0 as an identifier character, not as whitespace.
    assert bodies("SELECT 1 /*a='1'*/\u00a0") == []


def test_a_token_ends_the_run() -> None:
    assert bodies("SELECT /*a='1'*/ 1") == []
    assert bodies("SELECT 1 /*a='1'*/ x /*b='2'*/") == ["b='2'"]


def test_a_later_statement_ends_the_run() -> None:
    assert bodies(f"UPDATE t SET a = 1 {TAG}; SELECT 1") == []


# `--` comments


def test_line_comment_at_the_end() -> None:
    info = scan_tail("SELECT 1 -- note")
    assert info == ([], True, False, False)


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
def test_line_comment_ended_by_a_line_break(newline: str) -> None:
    info = scan_tail(f"SELECT 1 -- note{newline}")
    assert info == ([], False, False, False)


def test_carriage_return_ends_a_line_comment() -> None:
    assert scan_tail("SELECT 1 -- a\r, 'x\r' -- b").ends_in_line_comment
    assert not scan_tail("SELECT 1 --\rSELECT 2").ends_in_line_comment
    assert not scan_tail("--\r';").ends_in_line_comment


def test_block_comment_inside_a_line_comment_is_text() -> None:
    sql = f"SELECT 1 -- {TAG}"
    assert scan_tail(sql) == ([], True, False, False)


def test_line_comments_inside_the_run() -> None:
    sql = "SELECT 1 /*a='1'*/ -- x\n/*b='2'*/ -- y"
    info = scan_tail(sql)
    assert [span.body(sql) for span in info.run] == ["a='1'", "b='2'"]
    assert info.ends_in_line_comment
    assert not info.ends_with_block


def test_line_comment_after_an_operator() -> None:
    # PostgreSQL ends an operator where `--` starts: `+--` is `+` and a comment.
    assert scan_tail("SELECT 1 +-- x") == ([], True, False, False)


def test_single_dash_and_slash_are_tokens() -> None:
    assert bodies("SELECT 2 /*a='1'*/ - 1") == []
    assert bodies("SELECT 2 /*a='1'*/ / 1") == []
    assert bodies("SELECT 2 - 1 /*a='1'*/") == ["a='1'"]


# Block comments


def test_nested_comment_is_one_comment_and_not_slash_free() -> None:
    sql = "SELECT 1 /* outer /* inner */ still outer */"
    info = scan_tail(sql)
    assert len(info.run) == 1
    assert info.run[0] == CommentSpan(9, len(sql), closed=True, slash_free=False)


def test_text_inside_a_nested_comment_is_not_a_comment_of_the_run() -> None:
    sql = f"SELECT 1 /* x {TAG} */"
    assert len(scan_tail(sql).run) == 1


def test_slash_in_the_body() -> None:
    sql = "SELECT 1 /*route='/x'*/"
    assert scan_tail(sql).run[0].slash_free is False


def test_star_adjacent_comment() -> None:
    # `*/*` closes the nested comment, then `*auditstream=…*/` closes the outer one.
    sql = "SELECT 1 /* outer /* inner */*auditstream='x'*/"
    assert scan_tail(sql).run == [CommentSpan(9, len(sql), closed=True, slash_free=False)]


def test_returning_star_then_comment() -> None:
    sql = f"DELETE FROM t RETURNING *{TAG}"
    assert bodies(sql) == [TAG[2:-2]]


def test_unterminated_comment_runs_to_the_end() -> None:
    sql = "SELECT 1 /* open /* nested */"
    info = scan_tail(sql)
    assert info.run == [CommentSpan(9, len(sql), closed=False, slash_free=False)]
    assert info.run[0].body(sql) == " open /* nested */"


def test_empty_comment() -> None:
    assert bodies("SELECT 1 /**/") == [""]


# String literals


def test_string_literal_hides_a_comment() -> None:
    quoted = TAG.replace("'", "''")
    assert bodies(f"SELECT '{quoted}'") == []


def test_doubled_quote_in_a_string() -> None:
    sql = "SELECT 'it''s /*a=''1''*/' /*b='2'*/"
    assert bodies(sql) == ["b='2'"]


def test_backslash_does_not_escape_with_standard_conforming_strings() -> None:
    sql = "SELECT 'a\\' /*b='2'*/"
    assert bodies(sql) == ["b='2'"]


def test_backslash_escapes_without_standard_conforming_strings() -> None:
    # With standard_conforming_strings off, `\'` does not end the string: all of it is text.
    sql = "SELECT 'a\\' /*b='2'*/"
    assert bodies(sql, standard_conforming_strings=False) == []
    sql = "SELECT 'a\\\\' /*b='2'*/"
    assert bodies(sql, standard_conforming_strings=False) == ["b='2'"]


def test_bit_strings_take_no_backslash_escape() -> None:
    for prefix in ("B", "b", "X", "x"):
        sql = f"SELECT {prefix}'1\\' /*b='2'*/"
        assert bodies(sql, standard_conforming_strings=False) == ["b='2'"], prefix


def test_unicode_and_national_strings_lex_as_plain_quotes() -> None:
    assert bodies("SELECT U&'d\\0061t' /*b='2'*/") == ["b='2'"]
    assert bodies("SELECT N'x\\' /*b='2'*/") == ["b='2'"]


def test_unterminated_string_runs_to_the_end() -> None:
    assert scan_tail(f"SELECT 'open {TAG}") == ([], False, False, True)


def test_backslash_before_a_line_comment_depends_on_the_setting() -> None:
    sql = "SELECT 1 = '\\' -- '"
    assert not scan_tail(sql, standard_conforming_strings=False).ends_in_line_comment
    assert scan_tail(sql, standard_conforming_strings=True).ends_in_line_comment


# Escape strings


@pytest.mark.parametrize("prefix", ["E", "e"])
def test_escape_string_with_backslash_quote(prefix: str) -> None:
    sql = f"SELECT {prefix}'a\\' {TAG} ' /*b='2'*/"
    assert bodies(sql) == ["b='2'"]


def test_escape_string_with_escaped_backslash() -> None:
    assert bodies("SELECT E'a\\\\' /*b='2'*/") == ["b='2'"]


def test_e_inside_an_identifier_does_not_start_an_escape_string() -> None:
    # `typE'…'` is the identifier `typE` and a plain string, where `\` does not escape.
    assert bodies("SELECT typE'a\\' /*b='2'*/") == ["b='2'"]
    assert bodies("SELECT 1E'a\\' /*b='2'*/") == ["b='2'"]


def test_escape_string_continuation_keeps_escapes() -> None:
    # `E'…'<newline>'…'` is one string: the `\'` of the second part is escaped too.
    sql = "SELECT E'a'\n'b\\' /*x='1'*/ '"
    assert bodies(sql) == []
    sql = "SELECT E'a' -- note\n  'b\\' /*x='1'*/ ' /*y='2'*/"
    assert bodies(sql) == ["y='2'"]


def test_continuation_needs_a_line_break() -> None:
    # Without a line break, the next `'` starts a plain string, where `\` does not escape.
    assert bodies("SELECT E'a' 'b\\' /*x='1'*/") == ["x='1'"]


def test_continuation_does_not_cross_a_block_comment() -> None:
    sql = "SELECT E'a'\n/*c='1'*/\n'b\\' /*x='2'*/"
    assert bodies(sql) == ["x='2'"]


def test_escape_string_doubling_and_continuation_hide_a_line_comment() -> None:
    assert not scan_tail("SELECT E'a'\n'b\\' -- '").ends_in_line_comment
    assert not scan_tail("SELECT E'a''\\' -- '").ends_in_line_comment


def test_unterminated_escape_string_runs_to_the_end() -> None:
    assert scan_tail(f"SELECT E'open\\' {TAG}") == ([], False, False, True)
    # No `'` after the line break: the string ended, and the `--` comment is a real one.
    assert scan_tail("SELECT E'a'\n -- open") == ([], True, False, False)


# Quoted identifiers


def test_quoted_identifier_hides_a_comment() -> None:
    assert bodies(f'SELECT 1 AS "{TAG}"') == []
    assert bodies('SELECT 1 AS "a""/*b*/" /*c=\'1\'*/') == ["c='1'"]


def test_unterminated_quoted_identifier_runs_to_the_end() -> None:
    assert scan_tail(f'SELECT "open {TAG}') == ([], False, False, True)


# Dollar quoting


@pytest.mark.parametrize("tag", ["$$", "$fn$", "$_x1$", "$é$"])
def test_dollar_quoted_string_hides_a_comment(tag: str) -> None:
    sql = f"SELECT {tag} */ {TAG} -- {tag} /*b='2'*/"
    assert bodies(sql) == ["b='2'"]


def test_dollar_quote_ends_only_at_its_own_tag() -> None:
    sql = f"SELECT $a$ $b$ {TAG} $a$"
    assert bodies(sql) == []
    sql = f"SELECT $a$ $b$ $a$ {TAG}"
    assert bodies(sql) == [TAG[2:-2]]


def test_positional_parameter_is_not_a_dollar_quote() -> None:
    assert bodies(f"UPDATE t SET a = $1 WHERE id = $2 {TAG}") == [TAG[2:-2]]


def test_dollar_inside_an_identifier_is_not_a_dollar_quote() -> None:
    assert bodies(f"SELECT a$b$ {TAG}") == [TAG[2:-2]]


@pytest.mark.parametrize("prefix", ["x", "z", "A", "Z", "_", "é", "\x80", "x0", "x9", "x$"])
def test_dollar_after_any_identifier_character_opens_no_quote(prefix: str) -> None:
    # scan.l: `identifier` is `{ident_start}{ident_cont}*`, and `ident_cont` holds A-Z, a-z,
    # `_`, \x80-\xff, digits and `$`: `Z$a$` is one identifier, so `--` starts a comment.
    assert scan_tail(f"SELECT {prefix}$a$ -- $a$").ends_in_line_comment
    assert scan_tail(f"{prefix}$a$ -- $a$").ends_in_line_comment


@pytest.mark.parametrize("before", [" ", "^", "(", "@", "[", "`"])
def test_dollar_after_another_character_opens_a_quote(before: str) -> None:
    assert not scan_tail(f"SELECT 2{before}$a$ -- $a$").ends_in_line_comment


def test_dollar_right_after_a_one_letter_identifier_at_the_start() -> None:
    # `e$a$` is one identifier, so `/*` opens a comment; a dollar quote would hide it.
    assert len(scan_tail("e$a$/*").run) == 1


@pytest.mark.parametrize(
    "sql", ["SELECT $a$x$a$, '$a$' /*k='v'*/", "SELECT a$/*k='v'*/", "SELECT 1 -/*k='v'*/"]
)
def test_comment_right_after_a_dollar_quote_or_an_operator_is_the_run(sql: str) -> None:
    info = scan_tail(sql)
    assert [span.body(sql) for span in info.run] == ["k='v'"]
    assert info.ends_with_block


def test_unterminated_dollar_quote_runs_to_the_end() -> None:
    assert scan_tail(f"SELECT $x$ open {TAG}") == ([], False, False, True)


# Placeholders and other tokens


@pytest.mark.parametrize("placeholder", ["%s", "%(name)s", "?", ":name"])
def test_placeholders_are_tokens(placeholder: str) -> None:
    assert bodies(f"SELECT {placeholder} {TAG}") == [TAG[2:-2]]
    assert bodies(f"SELECT {TAG} {placeholder}") == []


# Offsets are code points, as in `right(current_query(), 4096)`


def test_offsets_count_code_points() -> None:
    sql = "SELECT '日本語😀' /*a='1'*/"
    span = scan_tail(sql).run[0]
    assert span.start == sql.index("/*")
    assert span.body(sql) == "a='1'"


def test_in_tail_window() -> None:
    sql = "x" * (TAIL_WINDOW + 10)
    assert in_tail_window(sql, 10)
    assert not in_tail_window(sql, 9)
    assert in_tail_window("short", 0)


# Cheap checks


def test_has_marker() -> None:
    assert has_marker(f"SELECT 1 {TAG}")
    assert not has_marker("SELECT 1 /*traceparent='x'*/")
    far = f"SELECT '{TAG}' " + "x" * (2 * TAIL_WINDOW)
    assert not has_marker(far)


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT 1", False),
        ("SELECT 1 /*a*/", True),
        ("SELECT 1 /*a*/ ;\n", True),
        ("SELECT 1 -- x", True),
        ("SELECT 1 -- x\n;", True),
        ("SELECT 1 -- x\nWHERE true", False),
        ("SELECT 2 */", True),
        ("*/", False),
        ("", False),
    ],
)
def test_may_end_with_run(sql: str, expected: bool) -> None:
    assert may_end_with_run(sql) is expected


def test_may_end_with_run_holds_whenever_a_run_or_line_comment_ends_the_text() -> None:
    samples = [
        f"SELECT 1 {TAG}",
        f"SELECT 1 {TAG} -- x",
        "SELECT 1 -- x",
        f"SELECT 1 -- x\n{TAG};",
    ]
    for sql in samples:
        info = scan_tail(sql)
        assert info.run or info.ends_in_line_comment
        assert may_end_with_run(sql), sql


# Text that ends inside a quoted token (F-004): encoders refuse it rather than append a tag.


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'abc",
        "SELECT 'it''s",
        "SELECT E'a\\'",
        "SELECT E'a'\n'b",
        "SELECT U&'abc",
        "SELECT X'0f",
        'SELECT "abc',
        "SELECT $$abc",
        "SELECT $q$abc $$",
        "SELECT 1 /*c='1'*/ 'abc */",
    ],
)
def test_text_ending_inside_a_quoted_token(sql: str) -> None:
    assert may_end_in_quote(sql)
    assert scan_tail(sql) == ([], False, False, True)


def test_backslash_escapes_an_ending_quote_only_when_the_setting_is_off() -> None:
    assert scan_tail("SELECT 'a\\'", standard_conforming_strings=False).ends_in_quote
    assert not scan_tail("SELECT 'a\\'").ends_in_quote


@pytest.mark.parametrize(
    "sql", ["SELECT 'abc'", "SELECT 'it''s'", 'SELECT "a"', "SELECT $$a$$", "SELECT $1", "SELECT 1"]
)
def test_text_ending_after_a_closed_quote(sql: str) -> None:
    assert not scan_tail(sql).ends_in_quote
    assert may_end_in_quote(sql) is (sql != "SELECT 1")
