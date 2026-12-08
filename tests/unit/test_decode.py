"""`decode_sql` and `is_tagged`: the reader of `spec/transport.md`, in Python (DESIGN 2.5).

The engine's PostgreSQL reader is the authority; `tests/integration/test_decoder_parity.py`
runs the cases of this module that differ from a lexical reading against it.
"""

from __future__ import annotations

import base64
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from auditstream.transport import Decoded, decode_sql, is_tagged

#: `ceil(512 * 4 / 3)`, the longest value of the `auditstream` key ("Size limits").
MAX_ENCODED_CHARS = 683
USR_42 = "eyJ0eXBlIjoidXNlciIsImlkIjoidXNyXzQyIn0"
ACTOR = {"type": "user", "id": "usr_42"}
FOUND = Decoded(ACTOR, None, "comment")
ABSENT = Decoded(None, None, None)
INVALID = Decoded(None, None, "invalid")


def b64(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def tagged(payload: str | bytes, sql: str = "UPDATE invoice SET status = 'ok'") -> str:
    return f"{sql} /*auditstream='{b64(payload)}'*/"


def decode_payload(payload: str | bytes) -> Decoded:
    return decode_sql(tagged(payload))


# Worked examples of `spec/transport.md`


def test_worked_example_1() -> None:
    sql = f"UPDATE invoice SET status = $1 WHERE id = $2 /*auditstream='{USR_42}'*/"
    assert decode_sql(sql) == FOUND
    assert is_tagged(sql)


def test_worked_example_2() -> None:
    encoded = (
        "eyJ0eXBlIjoiYWlfYWdlbnQiLCJpZCI6ImJpbGxpbmctYWdlbnQiLCJvbkJlaGFsZk9mIjp7InR5cGUiOiJ1c2Vy"
        "IiwiaWQiOiJ1c3JfNDIifSwidGVuYW50Ijoib3JnX2FjbWUifQ"
    )
    sql = (
        "UPDATE invoice SET status = $1 WHERE id = $2 /*traceparent='00-4bf92f3577b34da6a3ce929"
        f"d0e0e4736-00f067aa0ba902b7-01',auditstream='{encoded}'*/"
    )
    assert decode_sql(sql) == Decoded(
        {
            "type": "ai_agent",
            "id": "billing-agent",
            "onBehalfOf": {"type": "user", "id": "usr_42"},
            "tenant": "org_acme",
        },
        None,
        "comment",
    )


# Steps 1 and 2: the final comment of the tail


@pytest.mark.parametrize("suffix", ["", " ", ";", " \t\r\n\f\v;", ";;\n"])
def test_trailing_whitespace_and_semicolons(suffix: str) -> None:
    assert decode_sql(f"SELECT 1 /*auditstream='{USR_42}'*/{suffix}") == FOUND


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "",
        "*/",
        f"SELECT 1 /*auditstream='{USR_42}'*/ WHERE true",
        f"SELECT 1 /*auditstream='{USR_42}'*/\u00a0",
        f"SELECT 1 /*auditstream='{USR_42}'*/ /*other='1'*/",
        f"SELECT 1 /*auditstream='{USR_42}'*/ -- x",
        f"SELECT 1 /*route='/x',auditstream='{USR_42}'*/",
        f"SELECT 1 /* x /*auditstream='{USR_42}'*/ */",
        f"SELECT '/*auditstream=''{USR_42}''*/'",
        f"SELECT 1 AS \"/*auditstream='{USR_42}'*/\"",
        f"SELECT $$ /*auditstream='{USR_42}'*/ $$",
    ],
)
def test_no_final_comment_with_a_key(sql: str) -> None:
    assert decode_sql(sql) == ABSENT
    assert not is_tagged(sql)


def test_an_earlier_comment_does_not_matter() -> None:
    sql = f"UPDATE /* hint */ invoice SET status = 'ok' /*other='1'*/ /*auditstream='{USR_42}'*/"
    assert decode_sql(sql) == FOUND


def test_comment_directly_after_a_star_is_not_read() -> None:
    # `RETURNING *` followed directly by the comment: readers reject a `/*` that follows `*`.
    assert decode_sql(f"DELETE FROM t RETURNING */*auditstream='{USR_42}'*/") == ABSENT
    assert decode_sql(f"DELETE FROM t RETURNING * /*auditstream='{USR_42}'*/") == FOUND


def test_comment_at_the_start() -> None:
    assert decode_sql(f"/*auditstream='{USR_42}'*/") == FOUND


def test_final_block_comment_inside_a_line_comment_is_read() -> None:
    # The reader does not lex the statement: it reads the final `/*…*/` of the tail even inside
    # a `--` comment ("Reader extraction algorithm for comments", informative note). That is
    # why encoders append after a line break when a statement ends inside a `--` comment.
    assert decode_sql(f"SELECT 1 -- /*auditstream='{USR_42}'*/") == FOUND


def test_line_break_after_a_line_comment() -> None:
    spoof = b64('{"type":"api_key","id":"key_9"}')
    sql = f"SELECT 1 -- /*auditstream='{spoof}'*/\n/*auditstream='{USR_42}'*/"
    assert decode_sql(sql) == FOUND


def test_tail_window() -> None:
    comment = f"/*auditstream='{USR_42}'*/"
    padding = 4096 - len(comment)
    assert decode_sql("SELECT 1 " + " " * padding + comment) == FOUND
    # The `/*` at the first character of the window: read, unless `*` comes right before it.
    at_start = "x" * 10 + comment + " " * padding
    assert decode_sql(at_start) == FOUND
    assert decode_sql("x" * 9 + "*" + comment + " " * padding) == ABSENT
    # Whitespace counts towards the window before it is stripped: the `/*` falls outside.
    assert decode_sql("SELECT 1 " + comment + " " * (padding + 1)) == ABSENT


def test_tail_window_counts_code_points() -> None:
    comment = f"/*auditstream='{USR_42}'*/"
    padding = "😀" * (4096 - len(comment))
    assert decode_sql("SELECT 1 " + comment + padding.replace("😀", " ")) == FOUND
    assert decode_sql("SELECT '" + padding + "' " + comment) == FOUND


# Step 3: pairs


def test_shared_comment_and_escaped_values() -> None:
    for body in (
        f"auditstream='{USR_42}',traceparent='00-1'",
        f"route='a,b',auditstream='{USR_42}'",
        f"route='O\\'Reilly',auditstream='{USR_42}'",
        f"route='x,auditstream=',auditstream='{USR_42}'",
        f"\\'='x',auditstream='{USR_42}'",
        f"\\'\\'='x\\'y',auditstream='{USR_42}'",
    ):
        assert decode_sql(f"SELECT 1 /*{body}*/") == FOUND, body


@pytest.mark.parametrize(
    "body",
    [
        "traceparent='00-1'",
        "route='foo,auditstream=',other='bar'",
        f" free text ,auditstream='{USR_42}' ",
        f"auditstream='{USR_42}',garbage",
    ],
)
def test_key_absent(body: str) -> None:
    assert decode_sql(f"SELECT 1 /*{body}*/") == ABSENT


def test_duplicate_key_is_invalid() -> None:
    assert decode_sql(f"SELECT 1 /*auditstream='{USR_42}',auditstream='{USR_42}'*/") == INVALID


# The value


@pytest.mark.parametrize(
    "value",
    [
        "",
        "!!!notbase64",
        f"{USR_42}=",
        "a",
        "abcde",
        "a+bc",
        "abc d",
        "A" * (MAX_ENCODED_CHARS + 1),
        "__79",  # invalid UTF-8
    ],
)
def test_malformed_value_is_invalid(value: str) -> None:
    assert decode_sql(f"SELECT 1 /*auditstream='{value}'*/") == INVALID


def test_size_limits() -> None:
    base = '{"type":"user","id":"'
    exact = base + "x" * (512 - len(base) - 2) + '"}'
    assert len(exact.encode()) == 512
    assert decode_payload(exact).actor_source == "comment"
    assert len(b64(exact)) == MAX_ENCODED_CHARS
    over = base + "x" * (513 - len(base) - 2) + '"}'
    assert decode_payload(over) == INVALID


def test_unused_bits_of_the_last_character_are_ignored() -> None:
    # `0` (52) and `1` (53) differ only in bits that a 39-character value does not use.
    assert USR_42.endswith("0")
    assert decode_sql(f"SELECT 1 /*auditstream='{USR_42[:-1]}1'*/") == FOUND


# The payload


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"\xef\xbb\xbf" + b'{"type":"user","id":"u"}',  # BOM: ::jsonb rejects it
        b'{"type":"user","id":"u"',
        b'{"type":"user","id":"u",}',
        b'{"type":"user","id":"u","n":NaN}',
        b'{"type":"user","id":"u","n":Infinity}',
        b'{"type":"user","id":"u","n":-Infinity}',
        b'{"type":"user","id":"u","n":1e1073741823}',
        b'{"type":"user","id":"u","n":1e131072}',
        b'{"type":"user","id":"u","n":1e-16384}',
        b'{"type":"user","id":"u","n":0.1e131073}',
        b'{"type":"user","id":"u","n":01}',
        b'{"type":"user",\x0b"id":"u"}',
        b'{"type":"user","id":"a\nb"}',
        b'{"type":"user","id":"u\x00"}',
        b'{"type":"user","id":"u\\u0000"}',
        b'{"type":"user","id":"u","x":"a\\u0000b"}',
        b'{"type":"user","id":"u","bad\\u0000k":1}',
        b'{"type":"user","id":"u\\u0000","id":"u1"}',
        b'{"type":"user","id":"u","x":["\\u0000"]}',
        b'{"type":"user","id":"u","x":[["\\u0000"]]}',
        b'{"type":"user","id":"u","x":{"y":"\\u0000"}}',
        b'{"type":"user","id":"u","x":"\\ud800"}',
        b'{"type":"user","id":"u","x":"\\udc00\\ud800"}',
        b'{"type":"user","id":"u","\\ud83d":1}',
        b'{"type":"user","id":"\xff"}',
    ],
)
def test_malformed_json_is_invalid(payload: bytes) -> None:
    assert decode_payload(payload) == INVALID


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        '"user"',
        "1",
        "null",
        "true",
        '{"id":"u"}',
        '{"type":"bot","id":"u"}',
        '{"type":"USER","id":"u"}',
        '{"type":1,"id":"u"}',
        '{"type":null,"id":"u"}',
        '{"type":"user"}',
        '{"type":"user","id":""}',
        '{"type":"user","id":42}',
        '{"type":"user","id":null}',
        '{"type":"user","id":"u","tenant":""}',
        '{"type":"user","id":"u","tenant":123}',
        '{"type":"user","id":"u","tenant":null}',
        '{"type":"ai_agent","id":"a","onBehalfOf":null}',
        '{"type":"ai_agent","id":"a","onBehalfOf":"usr_42"}',
        '{"type":"ai_agent","id":"a","onBehalfOf":{"type":"bot","id":"b"}}',
        '{"type":"ai_agent","id":"a","onBehalfOf":{"type":"user"}}',
        '{"type":"ai_agent","id":"a","onBehalfOf":{"type":"user","id":""}}',
        '{"type":"ai_agent","id":"a","onBehalfOf":{"type":"user","id":"u","tenant":""}}',
        '{"type":"ai_agent","id":"a","onBehalfOf":{"type":"user","id":"u","onBehalfOf":null}}',
        '{"type":"user","id":"u","context":null}',
        '{"type":"user","id":"u","context":"bad"}',
        '{"type":"user","id":"u","context":[]}',
        '{"type":"user","id":"u","context":{"requestId":""}}',
        '{"type":"user","id":"u","context":{"source":1}}',
        '{"type":"user","id":"u","context":{"ip":null}}',
        '{"type":"user","id":"u","context":{"userAgent":false}}',
        '{"type":"user","id":"","id":"u","type":"bot"}',
    ],
)
def test_schema_violation_is_invalid(payload: str) -> None:
    assert decode_payload(payload) == INVALID


def test_context_is_split_from_the_actor() -> None:
    payload = '{"type":"service","id":"w","tenant":"t","context":{"requestId":"r","source":"s"}}'
    assert decode_payload(payload) == Decoded(
        {"type": "service", "id": "w", "tenant": "t"},
        {"requestId": "r", "source": "s"},
        "comment",
    )


def test_empty_context_is_kept() -> None:
    assert decode_payload('{"type":"user","id":"u","context":{}}') == Decoded(
        {"type": "user", "id": "u"}, {}, "comment"
    )


def test_unknown_keys_are_kept() -> None:
    payload = (
        '{"type":"ai_agent","id":"a","future":{"k":[1,null,true]},'
        '"onBehalfOf":{"type":"user","id":"u","x":"y"},'
        '"context":{"requestId":"r","ip":"::1","futureCtx":42}}'
    )
    assert decode_payload(payload) == Decoded(
        {
            "type": "ai_agent",
            "id": "a",
            "future": {"k": [1, None, True]},
            "onBehalfOf": {"type": "user", "id": "u", "x": "y"},
        },
        {"requestId": "r", "ip": "::1", "futureCtx": 42},
        "comment",
    )


def test_any_key_order_and_whitespace() -> None:
    payload = ' {\r\n "id" : "usr_42" ,\t"type":"user" } '
    assert decode_payload(payload) == FOUND


def test_last_duplicate_key_wins() -> None:
    assert decode_payload('{"type":"user","id":"x","id":"usr_42"}') == FOUND


def test_numbers_keep_their_exact_value() -> None:
    decoded = decode_payload(
        '{"type":"user","id":"u","n":[1.50,1e400,-0.0,12345678901234567890,1E2,1e131071]}'
    )
    assert decoded.actor is not None
    numbers = decoded.actor["n"]
    assert numbers == [
        Decimal("1.50"),
        Decimal("1e400"),
        Decimal("-0.0"),
        12345678901234567890,
        Decimal("100"),
        Decimal("1e131071"),
    ]
    assert isinstance(numbers, list)
    assert str(numbers[0]) == "1.50"


def test_text_that_is_kept() -> None:
    payload = (
        '{"type":"user","id":"usu\\u00e1rio-日本語","x":"\\ud83d\\ude00","y":"a\\\\u0000b",'
        '"z":"\ufeff"}'
    )
    assert decode_payload(payload) == Decoded(
        {"type": "user", "id": "usuário-日本語", "x": "😀", "y": "a\\u0000b", "z": "\ufeff"},
        None,
        "comment",
    )


def test_deep_nesting_within_the_limit() -> None:
    payload = '{"type":"user","id":"u","x":' + "[" * 230 + "]" * 230 + "}"
    assert decode_payload(payload).actor_source == "comment"


# Never raises


@given(st.text(alphabet=st.sampled_from(list("/*' \n-;,=auditstrem\\eyJ0_E$\"x"))))
def test_never_raises(sql: str) -> None:
    decoded = decode_sql(sql)
    assert decoded.actor_source in (None, "invalid", "comment")
    assert is_tagged(sql) is (decoded.actor_source == "comment")


@given(st.binary(max_size=600))
def test_never_raises_on_any_payload(payload: bytes) -> None:
    decoded = decode_payload(payload)
    assert decoded.actor_source in ("invalid", "comment")
