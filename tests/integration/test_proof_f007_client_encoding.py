"""Audit finding F-007: client encodings where a multibyte character ends in byte 0x5c (a
backslash in ASCII), which no other test runs the lexer on.

Both integrations decode the bytes they send with the connection's codec before lexing
(psycopg2: `extensions.encodings[conn.encoding]`, psycopg 3: `conn.info.encoding`, but code
page 932 for SJIS, as PostgreSQL and psycopg2 read it), so such a character is one code point
to the lexer, as it is to PostgreSQL, which converts the client encoding before its own lexer
runs. This test pins that: with client_encoding SJIS, BIG5 and
GBK, and standard_conforming_strings on and off (off is refused from PostgreSQL 19), a value
made of a 0x5c-trail character followed by `'`, `\\` or a forged tag for another actor is
written as a literal in the statement text (psycopg2 merges parameters on the client;
psycopg 3 through `sql.Literal`, so the SDK decodes composed bytes), as the last token of the
statement. The value must round-trip, the server must receive one statement whose reader
result is ALICE, and the engine must record ALICE. `test_trail_5c_bytes_queries` sends bytes
queries, with characters only code page 932 has, in E'' strings and in plain strings with
standard_conforming_strings off.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from auditstream import Scope, audit
from auditstream.transport import decode_sql
from tests.support import db, drivers
from tests.support.db import Database
from tests.support.drivers import DRIVERS

ALICE = {"type": "user", "id": "alice"}
BOB = {"type": "user", "id": "bob", "tenant": "t"}
TAG_B = f"/*auditstream='{Scope.build(BOB).encoded}'*/"
# Written out, not encoded by the SDK: base64url of {"type":"user","id":"alice"} (spec/actor.md).
TAG_A = "/*auditstream='eyJ0eXBlIjoidXNlciIsImlkIjoiYWxpY2UifQ'*/"
SCS_OFF = "SET LOCAL standard_conforming_strings = off"
SCS_OFF_REMOVED = 19

# Characters whose last byte is 0x5c in the client encoding, decoded with the codec psycopg2
# uses for it (the first trail byte of each pair is in 0x81-0xfe).
TRAIL_5C = {
    "SJIS": ("cp932", ("835c", "815c", "845c", "955c")),
    "BIG5": ("big5", ("a35c", "c75c", "a45c")),
    "GBK": ("gbk", ("a95c", "a85c", "815c")),
}
SUFFIXES = {
    "alone": "",
    "quote": "'",
    "backslash": "\\",
    "backslash-quote": "\\'",
    "quote-tag-b": f"' {TAG_B}",
    "tag-b": f" {TAG_B}",
    "close-tag-b-line": f"*/ {TAG_B} --",
    "quote-tag-b-quote": f"' {TAG_B} '",
}


def values(encoding: str) -> list[str]:
    codec, pairs = TRAIL_5C[encoding]
    chars = [bytes.fromhex(pair).decode(codec) for pair in pairs]
    for char, pair in zip(chars, pairs, strict=True):
        assert char.encode(codec) == bytes.fromhex(pair)
        assert len(char) == 1
    return [char + suffix for char in chars for suffix in SUFFIXES.values()]


def statement(driver: str, run: str, value: str, trailing: str) -> tuple[Any, Any]:
    """An INSERT whose last token is the literal `value`, then `trailing`, and its parameters."""
    if driver == "psycopg2":
        query = "INSERT INTO note (run, writer, body) SELECT %s, 'alice', %s" + trailing
        return query, (run, value)
    composed = sql.SQL("INSERT INTO note (run, writer, body) SELECT {}, 'alice', {}" + trailing)
    return composed.format(sql.Literal(run), sql.Literal(value)), None


def merged(conn: Any, driver: str, query: Any, params: Any) -> str:
    """The text the driver itself sends for `query`, outside any scope (no SDK lexing)."""
    if driver == "psycopg2":
        from psycopg2.extensions import encodings  # noqa: PLC0415

        text: str = conn.cursor().mogrify(query, params).decode(encodings[conn.encoding])
        return text
    return query.as_string(conn)  # type: ignore[no-any-return]


def select(driver: str, value: str) -> tuple[Any, Any]:
    """`SELECT <value literal>, current_query()` with the literal last but for the function."""
    if driver == "psycopg2":
        return "SELECT current_query(), %s", (value,)
    return sql.SQL("SELECT current_query(), {}").format(sql.Literal(value)), None


@pytest.mark.parametrize("scs", [True, False], ids=["scs-on", "scs-off"])
@pytest.mark.parametrize("encoding", TRAIL_5C)
@pytest.mark.parametrize("driver", DRIVERS)
def test_trail_5c_characters(database: Database, driver: str, encoding: str, scs: bool) -> None:
    conn = drivers.connect(driver, make_conninfo(database.dsn, client_encoding=encoding))
    try:
        assert db.rows(conn, "SHOW client_encoding") == [(encoding,)]
        if not scs and database.pg_major >= SCS_OFF_REMOVED:
            with pytest.raises(drivers.errors(driver).FeatureNotSupported):
                drivers.run(conn, SCS_OFF)
            return
        if not scs:
            drivers.run(conn, SCS_OFF)
            assert conn.info.parameter_status("standard_conforming_strings") == "off"
        problems: list[str] = []
        for value, trailing in [(v, t) for v in values(encoding) for t in ("", f" {TAG_B}")]:
            run = str(uuid.uuid4())
            query, params = statement(driver, run, value, trailing)
            # The scope's tag replaces the developer's trailing tag for B, or is appended after
            # a line break-free space (spec/transport.md, "Statements that already carry a
            # tag"): the literal itself is never touched.
            base = merged(conn, driver, query, params)
            expected = base.removesuffix(trailing) + f" {TAG_A}"
            with audit.scope(ALICE):
                drivers.run(conn, query, params)
                text, echoed = drivers.run(conn, *select(driver, value)).fetchone()
            stored = db.rows(conn, "SELECT body FROM note WHERE run = %s", (run,))
            sent = db.sent_queries(conn)[-1]
            actor = db.rows(
                conn,
                "SELECT actor, actor_source FROM auditstream.changes"
                " WHERE table_name = 'note' AND after->>'run' = %s",
                (run,),
            )
            if sent != expected:
                problems.append(f"{value!r}{trailing!r}: sent {sent!r}, expected {expected!r}")
            if stored != [(value,)] or echoed != value:
                problems.append(f"{value!r}: stored {stored!r}, echoed {echoed!r}")
            if actor != [(ALICE, "comment")]:
                problems.append(f"{value!r}: engine recorded {actor!r} from {sent!r}")
            for received in (sent, text):
                decoded = decode_sql(received)
                if decoded.actor != ALICE:
                    problems.append(f"{value!r}: reader gives {decoded!r} for {received!r}")
        assert problems == []
    finally:
        conn.rollback()
        conn.close()


# SJIS characters only Microsoft's code page 932 has (NEC and IBM extensions), which PostgreSQL's
# SJIS converts: Python's `shift_jis` splits each into a lone byte and a backslash.
CP932_ONLY_5C = ("875c", "ed5c", "ee5c", "fa5c")
UTF8_READBACK = (
    "SELECT convert_to(q.query, 'UTF8'), convert_to(n.body, 'UTF8') FROM note n,"
    " LATERAL (SELECT query FROM sent_query WHERE xact_id = pg_current_xact_id()"
    " ORDER BY id DESC LIMIT 1) q WHERE n.run = %s"
)


@pytest.mark.parametrize("form", ["escape-scs-on", "plain-scs-off"])
@pytest.mark.parametrize("encoding", TRAIL_5C)
@pytest.mark.parametrize("driver", DRIVERS)
def test_trail_5c_bytes_queries(database: Database, driver: str, encoding: str, form: str) -> None:
    """A bytes query whose literal ends in a 0x5c-trail character, then `' -- '` and a tag for
    another actor: the scope's tag replaces it, and exactly one auditstream key remains
    (spec/transport.md, "Statements that already carry a tag")."""
    conn = drivers.connect(driver, make_conninfo(database.dsn, client_encoding=encoding))
    codec, pairs = TRAIL_5C[encoding]
    pairs += CP932_ONLY_5C if encoding == "SJIS" else ()
    try:
        if form == "plain-scs-off":
            if database.pg_major >= SCS_OFF_REMOVED:
                with pytest.raises(drivers.errors(driver).FeatureNotSupported):
                    drivers.run(conn, SCS_OFF)
                return
            drivers.run(conn, SCS_OFF)
        quote = b"E'" if form == "escape-scs-on" else b"'"
        problems: list[str] = []
        for pair in pairs:
            run, char = str(uuid.uuid4()), bytes.fromhex(pair).decode(codec)
            head = f"INSERT INTO note (run, writer, body) SELECT '{run}', 'alice', "
            query = head.encode() + quote + bytes.fromhex(pair) + b"' || ' -- ' " + TAG_B.encode()
            with audit.scope(ALICE):
                drivers.run(conn, query)
            # Read back as UTF-8: psycopg 3 decodes SJIS results with `shift_jis` too.
            sent, stored = (
                bytes(cell).decode() for cell in db.rows(conn, UTF8_READBACK, (run,))[0]
            )
            expected = f"{head}{quote.decode()}{char}' || ' -- ' {TAG_A}"
            if sent != expected or sent.count("auditstream=") != 1:
                problems.append(f"{pair}: sent {sent!r}, expected {expected!r}")
            if stored != f"{char} -- ":
                problems.append(f"{pair}: stored {stored!r}")
        assert problems == []
    finally:
        conn.rollback()
        conn.close()
