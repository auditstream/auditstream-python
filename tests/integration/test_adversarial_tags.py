"""Adversarial tags against PostgreSQL through psycopg 3 (DESIGN 7, GHSA-vfwq-mx7g-cqqh).

Inside scope A, whatever tag-like text a statement holds (a tag for B, B in a string, an
identifier, a comment the reader skips, a malformed or duplicated key), the engine's reader
records A: the scope's tag replaces every `auditstream` pair of the trailing comment run, other
pairs stay, and exactly one `auditstream` key remains (spec/transport.md, "Statements that
already carry a tag"). Outside a scope an existing tag is kept, and the statement is still never
prepared on the server.

Statements carry no parameters, so the text the server receives (`sent_query`) is the text the
SDK sent.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from auditstream import Scope, audit
from auditstream.psycopg import AsyncAuditConnection, AuditConnection
from auditstream.transport import decode_sql
from tests.support import db
from tests.support.db import Database
from tests.support.tags import auditstream_keys, run_pairs

ALICE = {"type": "user", "id": "alice"}
BOB = {"type": "user", "id": "bob", "tenant": "t"}
TAG_A = f"auditstream='{Scope.build(ALICE).encoded}'"
TAG_B = f"auditstream='{Scope.build(BOB).encoded}'"
DOUBLED_B = TAG_B.replace("'", "''")  # inside a standard string
ESCAPED_B = TAG_B.replace("'", "\\'")  # inside E'…', or any string when the setting is off
TRACEPARENT = "traceparent='00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01'"
PREPARED_TAGS = (
    "SELECT count(*) FROM pg_prepared_statements"
    " WHERE statement LIKE '%' || 'auditstream' || '=' || '%'"
)
SCS_OFF = "SET LOCAL standard_conforming_strings = off"
# PostgreSQL 19 refuses the setting, so no statement is read with backslash escapes there; the
# case then checks that refusal instead (a test never skips).
SCS_OFF_REMOVED = 19

#: name: (text between INSERT and INTO, the `body` value, what follows the VALUES list).
CASES: dict[str, tuple[str, str, str]] = {
    "tag-for-b": ("", "'x'", f" /*{TAG_B}*/"),
    "b-in-string-literal": ("", "'x'", f" RETURNING '*/ /*{DOUBLED_B}*/'"),
    "b-in-escape-string": ("", "'x'", f" RETURNING E'\\' */ /*{ESCAPED_B}*/'"),
    "b-in-dollar-quote": ("", "'x'", f" RETURNING $q$*/ /*{TAG_B}*/$q$"),
    "b-in-quoted-identifier": ("", "'x'", f' RETURNING id AS "*/ /*{TAG_B}*/"'),
    "b-in-final-line-comment": ("", "'x'", f" -- /*{TAG_B}*/"),
    "nested-comments": ("", "'x'", f" /* outer /*{TAG_B}*/ */"),
    "returning-star-then-comment": ("", "'x'", f" RETURNING */*{TAG_B}*/"),
    "b-merged-with-traceparent": ("", "'x'", f" /*{TRACEPARENT},{TAG_B}*/"),
    "b-merged-with-escaped-route": ("", "'x'", f" /*route='O\\'Reilly',{TAG_B}*/"),
    "duplicate-key": ("", "'x'", f" /*{TAG_A},{TAG_B}*/"),
    "malformed-key": ("", "'x'", " /*auditstream='!!!'*/"),
    "a-then-line-comment": ("", "'x'", f" /*{TAG_A}*/ -- x"),
    "b-before-the-window": ("", "'x'", f" /*{TAG_B}*/" + " " * 5000),
    "b-in-a-long-statement": (f" /*{TAG_B}*/", "'" + "y" * 5000 + "'", ""),
    "standard-conforming-strings-off": ("", "'x'", f" RETURNING 'it\\'s */ /*{ESCAPED_B}*/'"),
}


def statement(run: str, writer: str, case: tuple[str, str, str]) -> str:
    head, body, tail = case
    return f"INSERT{head} INTO note (run, writer, body) VALUES ('{run}', '{writer}', {body}){tail}"


def other_pairs(sql: str, scs: bool) -> list[str]:
    pairs = run_pairs(sql, standard_conforming_strings=scs)
    return [pair for pair in pairs if not pair.startswith("auditstream='")]


def check_retagged(sql: str, sent: list[str], recorded: list[Any], *, scs: bool = True) -> None:
    """The statement was recorded for A, with one key, and kept its other pairs."""
    assert recorded == [("alice", "comment")]
    [text] = sent
    assert auditstream_keys(text, standard_conforming_strings=scs) == 1
    decoded = decode_sql(text)
    assert decoded.actor is not None
    assert decoded.actor["id"] == "alice"
    assert other_pairs(text, scs) == other_pairs(sql, scs)


def recorded(conn: psycopg.Connection[Any]) -> list[Any]:
    return [(a and a["id"], source) for a, _, source in db.changes(conn)]


@pytest.mark.parametrize("name", CASES)
def test_scope_wins_sync(database: Database, name: str) -> None:
    sql = statement(str(uuid.uuid4()), "alice", CASES[name])
    scs = name != "standard-conforming-strings-off"
    with AuditConnection.connect(database.dsn, prepare_threshold=0) as conn:
        if not scs and database.pg_major >= SCS_OFF_REMOVED:
            with pytest.raises(psycopg.errors.FeatureNotSupported):
                conn.execute(SCS_OFF)
            return
        if not scs:
            conn.execute(SCS_OFF)
            assert conn.info.parameter_status("standard_conforming_strings") == "off"
        with audit.scope(ALICE):
            conn.execute(sql)
        check_retagged(sql, db.sent_queries(conn), recorded(conn), scs=scs)
        assert conn.execute(PREPARED_TAGS).fetchone() == (0,)
        conn.rollback()


@pytest.mark.parametrize("name", CASES)
def test_scope_wins_async(database: Database, name: str) -> None:
    sql = statement(str(uuid.uuid4()), "alice", CASES[name])
    scs = name != "standard-conforming-strings-off"

    async def fetch(conn: psycopg.AsyncConnection[Any], query: str) -> list[Any]:
        cur = await conn.execute(query)
        return await cur.fetchall()

    async def main() -> None:
        async with await AsyncAuditConnection.connect(database.dsn, prepare_threshold=0) as conn:
            if not scs and database.pg_major >= SCS_OFF_REMOVED:
                with pytest.raises(psycopg.errors.FeatureNotSupported):
                    await conn.execute(SCS_OFF)
                return
            if not scs:
                await conn.execute(SCS_OFF)
            async with audit.scope(ALICE):
                await conn.execute(sql)
            sent = await fetch(
                conn,
                "SELECT query FROM sent_query WHERE xact_id = pg_current_xact_id() ORDER BY id",
            )
            changes = await fetch(
                conn,
                "SELECT actor->>'id', actor_source FROM auditstream.changes"
                " WHERE xact_id = pg_current_xact_id() ORDER BY id",
            )
            check_retagged(sql, [row[0] for row in sent], [tuple(r) for r in changes], scs=scs)
            assert await fetch(conn, PREPARED_TAGS) == [(0,)]
            await conn.rollback()

    asyncio.run(main())


@pytest.mark.parametrize(
    "tail",
    [f" /*{TAG_B}*/", f" /*{TRACEPARENT},{TAG_B}*/", f"\n/* note */ /*{TAG_B}*/;"],
    ids=["tag", "merged", "after-a-comment"],
)
def test_outside_a_scope_an_existing_tag_is_kept_and_never_prepared(
    database: Database, tail: str
) -> None:
    sql = statement(str(uuid.uuid4()), "bob", ("", "'x'", tail))
    with AuditConnection.connect(database.dsn, prepare_threshold=0) as conn:
        for _ in range(3):
            conn.execute(sql, prepare=True)
        assert db.sent_queries(conn) == [sql] * 3
        assert recorded(conn) == [("bob", "comment")] * 3
        # Through PgBouncer, pg_prepared_statements is read in the same transaction.
        assert conn.execute(PREPARED_TAGS).fetchone() == (0,)
        conn.rollback()


# --- 200 generated statements ------------------------------------------------------------------

#: Text that looks like a tag or like the end of a construct, used inside literals.
_BAIT = st.lists(
    st.sampled_from(
        ["x", f"/*{TAG_B}*/", f"*/ /*{TAG_B}*/", "-- ", TAG_B, "/*", "*/", ";", "\n", "$", '"', "%"]
    ),
    max_size=3,
).map("".join)
_LITERAL = st.one_of(
    _BAIT.map(lambda text: "'" + text.replace("'", "''") + "'"),
    _BAIT.map(lambda text: "E'\\'" + text.replace("'", "\\'") + "'"),
    _BAIT.map(lambda text: "$q$" + text.replace("$", "") + "$q$"),
)
_RETURNING = st.one_of(
    st.just(""),
    _LITERAL.map(lambda literal: f" RETURNING {literal}"),
    _BAIT.map(lambda text: ' RETURNING id AS "c' + text.replace('"', "") + '"'),
    st.just(" RETURNING *"),
)
_PAIR = st.sampled_from(
    [TAG_A, TAG_B, "auditstream='!!!'", TRACEPARENT, "route='O\\'Reilly'", "route='x,auditstream='"]
)
_COMMENT = st.one_of(
    st.lists(_PAIR, min_size=1, max_size=3).map(lambda pairs: "/*" + ",".join(pairs) + "*/"),
    st.sampled_from(["/**/", f"/* outer /*{TAG_B}*/ */", f"/*note: {TAG_B}*/"]),
    _BAIT.map(lambda text: "-- " + text.replace("\n", "") + "\n"),
)
_BLANK = st.sampled_from(["", " ", "\n", "\t", ";", " ;\n"])


@st.composite
def adversarial(draw: st.DrawFn, run: str) -> str:
    head = draw(st.sampled_from(["", f" /*{TAG_B}*/"]))
    body = " || ".join(draw(st.lists(_LITERAL, min_size=1, max_size=3)))
    tail = draw(_RETURNING)
    for comment in draw(st.lists(_COMMENT, max_size=4)):
        tail += draw(_BLANK) + comment
    tail += draw(_BLANK)
    if draw(st.booleans()):
        tail += " -- " + draw(_BAIT).replace("\n", "")
    return statement(run, "alice", (head, body, tail))


def test_generated_statements_record_the_scope(database: Database) -> None:
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn, prepare_threshold=0) as conn:

        @settings(
            max_examples=200,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow],
        )
        @given(adversarial(run))
        def send(sql: str) -> None:
            try:
                with audit.scope(ALICE):
                    conn.execute(sql)
                check_retagged(sql, db.sent_queries(conn), recorded(conn))
                assert conn.execute(PREPARED_TAGS).fetchone() == (0,)
            finally:
                conn.rollback()

        send()
