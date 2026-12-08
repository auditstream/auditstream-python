"""`decode_sql` against the engine's reader in PostgreSQL, which is the authority (DESIGN 2.5).

Each statement below is sent as it is, without parameters and never prepared, and the row it
writes must record what `decode_sql` says. The cases are those where the Python decoder could
drift from the reader: the reader reads text, not tokens; the tail window; the escaped pairs;
and what `::jsonb` accepts. The fixture cases of `transport/decode.json` run in
`tests/conformance/`.
"""

from __future__ import annotations

import base64
import json
from decimal import Decimal
from typing import Any

import pytest

from auditstream.transport import Decoded, DecodedJSON, decode_sql
from tests.support import db, env
from tests.support.db import Database

USR_42 = "eyJ0eXBlIjoidXNlciIsImlkIjoidXNyXzQyIn0"
KEY_9 = "eyJ0eXBlIjoiYXBpX2tleSIsImlkIjoia2V5XzkifQ"
INSERT = "INSERT INTO note (run, body) VALUES ('parity', 'x')"


def b64(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def payload(text: str | bytes) -> str:
    return f"{INSERT} /*auditstream='{b64(text)}'*/"


def number(value: str) -> str:
    return payload('{"type":"user","id":"u","n":' + value + "}")


def window(comment: str, before: str, after: int) -> str:
    """`comment` with `after` spaces after it, and `before` filling the text up to it."""
    return f"{INSERT} -- {before}\n{comment}" + " " * after


TAG = f"/*auditstream='{USR_42}'*/"
FILL = 4096 - len(TAG)

CASES = {
    # The reader reads text: a final comment inside a `--` comment is read.
    "inside-line-comment": f"{INSERT} -- /*auditstream='{USR_42}'*/",
    "inside-line-comment-then-break": f"{INSERT} -- /*auditstream='{KEY_9}'*/\n{TAG}",
    "star-adjacent": f"{INSERT} RETURNING */*auditstream='{USR_42}'*/",
    "star-then-space": f"{INSERT} RETURNING * /*auditstream='{USR_42}'*/",
    "nested-comment-before": f"{INSERT} /* a /* b */ c */ {TAG}",
    "nested-comment-around": f"{INSERT} /* a /*auditstream='{USR_42}'*/ */",
    "slash-in-body": f"{INSERT} /*route='/x',auditstream='{USR_42}'*/",
    # The tail window.
    "window-at-start": window(TAG, "x" * 4000, FILL),
    "window-star-before": window(TAG, "x" * 4000 + "*", FILL),
    "window-outside": window(TAG, "x" * 4000, FILL + 1),
    # Pairs.
    "key-inside-earlier-value": f"{INSERT} /*route='x,auditstream=',auditstream='{USR_42}'*/",
    "escaped-value": f"{INSERT} /*route='O\\'Reilly',auditstream='{USR_42}'*/",
    "strict-before-escaped": f"{INSERT} /*route='a\\',auditstream='{USR_42}'*/",
    "escaped-duplicate": f"{INSERT} /*r='O\\'R',auditstream='{USR_42}',auditstream='{KEY_9}'*/",
    "escaped-quote-key": f"{INSERT} /*\\'='x',auditstream='{USR_42}'*/",
    "escaped-quotes-key": f"{INSERT} /*\\'\\'='x\\'y',auditstream='{USR_42}'*/",
    "escaped-backslashes": f"{INSERT} /*r='a\\\\\\'b',auditstream='{USR_42}'*/",
    # The value.
    "unused-bits": f"{INSERT} /*auditstream='{USR_42[:-1]}1'*/",
    "length-683": payload('{"type":"user","id":"' + "x" * 489 + '"}'),
    "length-684": f"{INSERT} /*auditstream='{'A' * 684}'*/",
    # JSON as `::jsonb` takes it.
    "bom": payload(b"\xef\xbb\xbf" + b'{"type":"user","id":"u"}'),
    "bom-in-string": payload('{"type":"user","id":"﻿u"}'),
    "lone-surrogate": payload('{"type":"user","id":"u","x":"\\ud800"}'),
    "reversed-surrogates": payload('{"type":"user","id":"u","x":"\\udc00\\ud800"}'),
    "surrogate-pair": payload('{"type":"user","id":"u","x":"\\ud83d\\ude00"}'),
    "nul-in-list": payload('{"type":"user","id":"u","x":["\\u0000"]}'),
    "escaped-backslash-u0000": payload('{"type":"user","id":"u\\\\u0000"}'),
    "duplicate-key": payload('{"type":"user","id":"x","id":"usr_42"}'),
    "deep-nesting": payload('{"type":"user","id":"u","x":' + "[" * 230 + "]" * 230 + "}"),
    "big-integer": number("12345678901234567890"),
    "fraction": number("1.50"),
    "exponent": number("1E2"),
    "largest-exponent": number("1e131071"),
    "exponent-overflow": number("1e131072"),
    "fraction-and-exponent-overflow": number("0.1e131073"),
    "smallest-scale": number("1e-16383"),
    "scale-overflow": number("1e-16384"),
    "huge-exponent": number("1e1073741823"),
    # F-073: a zero at the exponent limit; see PG15_REJECTS.
    "zero-at-exponent-limit": number("0e1073741823"),
    "zero-fraction-at-exponent-limit": number("0.0e1073741823"),
    "negative-zero-at-exponent-limit": number("-0E1073741823"),
    "zero-past-exponent-limit": number("0e1073741824"),
    "zero-at-negative-exponent-limit": number("0e-1073741823"),
    "negative-zero": number("-0.0"),
    # F-072: the numeric limits, sign, point and zero.
    "f072-10e131071": number("10e131071"),
    "f072-neg-1e131071": number("-1e131071"),
    "f072-1.5e131070": number("1.5e131070"),
    "f072-0.01e131072": number("0.01e131072"),
    "f072-1.5e-16382": number("1.5e-16382"),
    "f072-1.5e-16383": number("1.5e-16383"),
    "f072-lone-low-surrogate": payload('{"type":"user","id":"\\udfff"}'),
    "f072-two-on-behalf-of": payload(
        '{"type":"ai_agent","id":"a","onBehalfOf":{"type":"ai_agent","id":"b",'
        '"onBehalfOf":{"type":"user","id":"u"}}}'
    ),
    "f072-not-ending-with-comment": f"{INSERT} -- /*auditstream='{USR_42}'ab",
    "f072-last-slash-not-opening": f"{INSERT} /* c /xauditstream='{USR_42}'*/",
    # The checks of the reader.
    "empty-context": payload('{"type":"user","id":"u","context":{}}'),
    "null-context": payload('{"type":"user","id":"u","context":null}'),
    "null-tenant": payload('{"type":"user","id":"u","tenant":null}'),
    "null-on-behalf-of": payload('{"type":"ai_agent","id":"a","onBehalfOf":null}'),
    "nested-null-on-behalf-of": payload(
        '{"type":"ai_agent","id":"a","onBehalfOf":{"type":"user","id":"u","onBehalfOf":null}}'
    ),
    "unknown-keys": payload(
        '{"type":"user","id":"u","x":{"k":[1,null,true]},'
        '"onBehalfOf":{"type":"user","id":"v","y":1},"context":{"ip":"::1","z":2}}'
    ),
}

# PostgreSQL 15's `numeric_in` rejects an exponent of 1073741823 (INT_MAX / 2) even for a
# zero; 16 to 19 accept it, and `decode_sql` reads as they do.
PG15_REJECTS = {
    "zero-at-exponent-limit",
    "zero-fraction-at-exponent-limit",
    "negative-zero-at-exponent-limit",
}


def _decimal_json(text: str | None) -> DecodedJSON:
    if text is None:
        return None
    # `numeric` prints `1e131071` with every digit, past Python's limit for `int`.
    value: DecodedJSON = json.loads(text, parse_float=Decimal, parse_int=Decimal)
    return value


def recorded(conn: Any, sql: str) -> Decoded:
    """What the engine recorded for `sql`: `jsonb` read as text, so numbers stay exact."""
    conn.execute(sql)
    rows = conn.execute(
        "SELECT actor::text, context::text, actor_source FROM auditstream.changes"
        " WHERE xact_id = pg_current_xact_id() ORDER BY id"
    ).fetchall()
    assert len(rows) == 1
    actor, context, source = rows[0]
    return Decoded(_decimal_json(actor), _decimal_json(context), source)  # type: ignore[arg-type]


@pytest.mark.parametrize(("name", "sql"), CASES.items(), ids=CASES.keys())
def test_decode_sql_matches_the_engine(database: Database, name: str, sql: str) -> None:
    with db.connect(database.dsn) as conn:
        try:
            if name in PG15_REJECTS and env.pg_major() == 15:
                assert decode_sql(sql).actor_source == "comment"
                assert recorded(conn, sql) == Decoded(None, None, "invalid")
            else:
                assert decode_sql(sql) == recorded(conn, sql)
        finally:
            conn.rollback()


def test_the_cases_cover_each_outcome() -> None:
    sources = {decode_sql(sql).actor_source for sql in CASES.values()}
    assert sources == {None, "invalid", "comment"}
