"""sqlcommenter pairs (`auditstream._sqlcommenter`, DESIGN 2.3).

The rules are step 3 of "Reader extraction algorithm for comments" in `spec/transport.md`, as
the engine's PostgreSQL reader runs them.
"""

from __future__ import annotations

import pytest

from auditstream._sqlcommenter import Pair, Tag, find_tag, parse_pairs, read_pairs

TRACEPARENT = "traceparent='00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01'"


def keys(pairs: list[Pair] | None) -> list[tuple[str, str]] | None:
    return None if pairs is None else [(pair.key, pair.value) for pair in pairs]


# Strict parsing


def test_one_pair_and_its_offsets() -> None:
    body = "a='1'"
    assert parse_pairs(body, escaped=False) == [Pair("a", "1", 0, 5)]


def test_pairs_keep_their_text() -> None:
    body = f"{TRACEPARENT},auditstream='abc',route='a,b'"
    pairs = parse_pairs(body, escaped=False)
    assert pairs is not None
    assert [body[pair.start : pair.end] for pair in pairs] == [
        TRACEPARENT,
        "auditstream='abc'",
        "route='a,b'",
    ]


def test_empty_body_is_an_empty_list() -> None:
    assert parse_pairs("", escaped=False) == []


def test_empty_value() -> None:
    assert keys(parse_pairs("a=''", escaped=False)) == [("a", "")]


@pytest.mark.parametrize("key", ["a", "A-z_0.9", "%20", "!~*()", "db.driver", "*auditstream"])
def test_key_characters(key: str) -> None:
    assert keys(parse_pairs(f"{key}='v'", escaped=False)) == [(key, "v")]


@pytest.mark.parametrize(
    "body",
    [
        " a='1'",  # free-form text
        "a='1' ",  # trailing space
        "a='1',",  # trailing comma
        "a='1',,b='2'",  # empty pair
        ",a='1'",  # leading comma
        "a='1' ,b='2'",  # space before the comma
        "a='1', b='2'",  # space after the comma
        "='1'",  # empty key
        "a b='1'",  # space in the key
        "a/b='1'",  # slash in the key
        "a:b='1'",  # colon in the key
        "a=b='1'",  # equals sign in the key
        "a='1",  # unterminated value
        "a=1",  # unquoted value
        "a='1'b='2'",  # no separator
        "a='1',garbage",  # trailing garbage
        "a",
        " free text ,auditstream='abc' ",
    ],
)
def test_not_a_pair_list(body: str) -> None:
    assert parse_pairs(body, escaped=False) is None


def test_value_ends_at_the_first_quote() -> None:
    # `route='foo,auditstream='` is one pair; what follows must be a separator.
    assert keys(parse_pairs("route='foo,auditstream=',other='bar'", escaped=False)) == [
        ("route", "foo,auditstream="),
        ("other", "bar"),
    ]


def test_strict_mode_takes_no_escape() -> None:
    assert parse_pairs("route='O\\'Reilly'", escaped=False) is None
    assert keys(parse_pairs("route='a\\'", escaped=False)) == [("route", "a\\")]


# Escaped parsing (Drizzle and Google sqlcommenter)


def test_escaped_quote_in_a_value() -> None:
    body = "route='O\\'Reilly',auditstream='abc'"
    assert keys(parse_pairs(body, escaped=True)) == [
        ("route", "O\\'Reilly"),
        ("auditstream", "abc"),
    ]


def test_escaped_backslash_ends_before_the_quote() -> None:
    assert keys(parse_pairs("a='x\\\\',b='2'", escaped=True)) == [("a", "x\\\\"), ("b", "2")]
    # Three backslashes: an escaped backslash, then an escaped quote.
    assert keys(parse_pairs("a='x\\\\\\'y',b='2'", escaped=True)) == [
        ("a", "x\\\\\\'y"),
        ("b", "2"),
    ]


def test_backslash_before_another_character_is_kept() -> None:
    assert keys(parse_pairs("a='x\\y\\'z'", escaped=True)) == [("a", "x\\y\\'z")]


def test_escaped_quote_in_a_key() -> None:
    assert keys(parse_pairs("O\\'Reilly='1'", escaped=True)) == [("O\\'Reilly", "1")]
    assert parse_pairs("O\\'Reilly='1'", escaped=False) is None


def test_key_of_escaped_quotes_only() -> None:
    # The engine checks the key for a forbidden character once `\\'` is removed; a key made only
    # of `\\'` has none, so it is a key (triggers/mod.rs, `v_key_check`).
    assert keys(parse_pairs("\\'='x',a='1'", escaped=True)) == [("\\'", "x"), ("a", "1")]
    assert keys(parse_pairs("\\'\\'='x\\'y'", escaped=True)) == [("\\'\\'", "x\\'y")]
    assert parse_pairs("\\'='x'", escaped=False) is None


def test_auditstream_value_takes_no_escape() -> None:
    # The `auditstream` value ends at the first quote even in escaped mode.
    assert keys(parse_pairs("auditstream='a\\',b='2'", escaped=True)) == [
        ("auditstream", "a\\"),
        ("b", "2"),
    ]
    # Any other key's value runs on past `\'`.
    assert parse_pairs("x='a\\',b='2'", escaped=True) is None


def test_unterminated_escaped_value() -> None:
    assert parse_pairs("a='x\\'", escaped=True) is None


# Strict, then escaped (`read_pairs`)


def test_read_pairs_is_strict_first() -> None:
    body = "route='a\\',auditstream='abc'"
    # Strict parsing finds the key (route's value is `a\`), so escaped parsing does not run.
    assert keys(read_pairs(body)) == [("route", "a\\"), ("auditstream", "abc")]


def test_read_pairs_falls_back_when_strict_finds_no_key() -> None:
    body = "route='O\\'Reilly',auditstream='abc'"
    assert keys(read_pairs(body)) == [("route", "O\\'Reilly"), ("auditstream", "abc")]


def test_read_pairs_without_an_escaped_quote_is_strict() -> None:
    assert keys(read_pairs(TRACEPARENT)) == [("traceparent", TRACEPARENT[13:-1])]
    assert read_pairs("not pairs") is None


def test_read_pairs_keeps_the_strict_result_when_escaped_fails() -> None:
    body = "a='\\'"
    # Strict: one pair `a` with value `\`. Escaped: unterminated. No tag either way.
    assert keys(read_pairs(body)) == [("a", "\\")]


# The `auditstream` key (`find_tag`)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("auditstream='abc'", Tag("found", "abc")),
        ("auditstream=''", Tag("found", "")),
        ("auditstream='!!!notbase64'", Tag("found", "!!!notbase64")),
        (f"{TRACEPARENT},auditstream='abc'", Tag("found", "abc")),
        (f"auditstream='abc',{TRACEPARENT}", Tag("found", "abc")),
        ("route='a,b',auditstream='abc'", Tag("found", "abc")),
        ("route='O\\'Reilly',auditstream='abc'", Tag("found", "abc")),
        ("\\'='x',auditstream='abc'", Tag("found", "abc")),
        ("\\'\\'='x\\'y',auditstream='abc'", Tag("found", "abc")),
        ("auditstream='abc',auditstream='abc'", Tag("invalid")),
        ("auditstream='a',x='1',auditstream='b'", Tag("invalid")),
        ("route='O\\'Reilly',auditstream='a',auditstream='b'", Tag("invalid")),
        (TRACEPARENT, Tag("absent")),
        ("", Tag("absent")),
        ("route='foo,auditstream=',other='bar'", Tag("absent")),
        (" free text ,auditstream='abc' ", Tag("absent")),
        ("auditstream='abc',garbage", Tag("absent")),
        ("Auditstream='abc'", Tag("absent")),
        ("auditstream ='abc'", Tag("absent")),
        ("xauditstream='abc'", Tag("absent")),
    ],
)
def test_find_tag(body: str, expected: Tag) -> None:
    assert find_tag(body) == expected


def test_find_tag_follows_the_engine_on_a_key_inside_an_earlier_value() -> None:
    # `route`'s value holds `,auditstream=`; the real key follows. The engine's reader records
    # it (the TypeScript decoder calls it invalid); the PostgreSQL reader is the authority.
    assert find_tag("route='x,auditstream=',auditstream='abc'") == Tag("found", "abc")
