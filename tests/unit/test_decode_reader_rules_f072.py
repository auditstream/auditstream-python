"""F-072: decode_sql's reader rules (text ending, last slash, surrogates, numeric limits)."""

from __future__ import annotations

import base64

import pytest

from auditstream import Actor, Scope
from auditstream.transport import Decoded, decode_sql

ALICE = Scope.build(Actor.user("alice")).encoded
ABSENT = Decoded(None, None, None)


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).rstrip(b"=").decode("ascii")


def payload(json_text: str) -> str:
    return f"SELECT 1 /*auditstream='{b64(json_text)}'*/"


def number(value: str) -> str:
    return payload('{"type":"user","id":"u","n":' + value + "}")


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT 1 -- /*auditstream='{ALICE}'ab",  # the text does not end with `*/`
        f"SELECT 1 /* c /xauditstream='{ALICE}'*/",  # the last `/` does not open a comment
    ],
)
def test_decode_reads_only_what_the_reader_extracts(sql: str) -> None:
    assert decode_sql(sql) == ABSENT


@pytest.mark.parametrize(
    "sql",
    [
        payload('{"type":"user","id":"\\udfff"}'),
        payload(
            '{"type":"ai_agent","id":"a","onBehalfOf":{"type":"ai_agent","id":"b",'
            '"onBehalfOf":{"type":"user","id":"u"}}}'
        ),
        number("1e-16384"),
        number("10e131071"),
        number("1.5e-16383"),
    ],
)
def test_decode_rejects_what_the_reader_rejects(sql: str) -> None:
    assert decode_sql(sql).actor_source == "invalid"


@pytest.mark.parametrize(
    "value", ["1e-16383", "1e131071", "-1e131071", "1.5e131070", "0.01e131072", "1.5e-16382"]
)
def test_decode_accepts_numbers_at_the_limits(value: str) -> None:
    assert decode_sql(number(value)).actor_source == "comment"
