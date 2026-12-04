"""Adversarial tags against PostgreSQL through psycopg 3 and psycopg2 (DESIGN 7,
GHSA-vfwq-mx7g-cqqh).

Inside scope A, whatever tag-like text a statement holds (a tag for B, B in a string, an
identifier, a comment the reader skips, a malformed or duplicated key), the engine's reader
records A: the scope's tag replaces every `auditstream` pair of the trailing comment run, other
pairs stay, and exactly one `auditstream` key remains (spec/transport.md, "Statements that
already carry a tag"). Outside a scope an existing tag is kept, and the statement is still never
prepared on the server.

Statements carry no parameters, so the text the server receives (`sent_query`) is the text the
SDK sent. The expected texts are written by hand and checked byte for byte, never through the
SDK's own lexer or decoder: only the trailing comment run may change, and the engine, not
Python, says which actor was recorded.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, NamedTuple

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from auditstream import Scope, UnsupportedQueryError, audit
from auditstream.psycopg import AsyncAuditConnection, AuditConnection
from tests.support import db, drivers
from tests.support.db import Database
from tests.support.drivers import DRIVERS, PREPARED_TAGS

ALICE = {"type": "user", "id": "alice"}
BOB = {"type": "user", "id": "bob", "tenant": "t"}
# Written out, not encoded by the SDK: base64url of {"type":"user","id":"alice"} (spec/actor.md).
TAG_A = "auditstream='eyJ0eXBlIjoidXNlciIsImlkIjoiYWxpY2UifQ'"
TAG_B = f"auditstream='{Scope.build(BOB).encoded}'"
A = f"/*{TAG_A}*/"
DOUBLED_B = TAG_B.replace("'", "''")  # inside a standard string
ESCAPED_B = TAG_B.replace("'", "\\'")  # inside E'…', or any string when the setting is off
TRACEPARENT = "traceparent='00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01'"
SCS_OFF = "SET LOCAL standard_conforming_strings = off"
# PostgreSQL 19 refuses the setting, so no statement is read with backslash escapes there; the
# case then checks that refusal instead (a test never skips).
SCS_OFF_REMOVED = 19


class Case(NamedTuple):
    """`INSERT{head} INTO note … VALUES (…, {body}){returning}` is the SQL part, which the SDK
    must send byte for byte; `trailing` is the comment run after it, which the server must
    receive as `sent` (written by hand from spec/transport.md, "Statements that already carry a
    tag"). `returned` is a subset of the row `RETURNING` gives, by column name: it proves the
    server read every literal as the test means it."""

    head: str
    body: str
    returning: str
    trailing: str
    sent: str
    returned: dict[str, Any]
    may_keep: str | None = None  # another `sent` the spec allows


CASES: dict[str, Case] = {
    "tag-for-b": Case("", "'x'", "", f" /*{TAG_B}*/", f" {A}", {}),
    "b-in-string-literal": Case(
        "", "'x'", f" RETURNING '*/ /*{DOUBLED_B}*/'", "", f" {A}", {"?column?": f"*/ /*{TAG_B}*/"}
    ),
    "b-in-escape-string": Case(
        "",
        "'x'",
        f" RETURNING E'\\' */ /*{ESCAPED_B}*/'",
        "",
        f" {A}",
        {"?column?": f"' */ /*{TAG_B}*/"},
    ),
    "b-in-dollar-quote": Case(
        "", "'x'", f" RETURNING $q$*/ /*{TAG_B}*/$q$", "", f" {A}", {"?column?": f"*/ /*{TAG_B}*/"}
    ),
    # PostgreSQL truncates identifiers to 63 bytes.
    "b-in-quoted-identifier": Case(
        "",
        "'x'",
        f' RETURNING body AS "*/ /*{TAG_B}*/"',
        "",
        f" {A}",
        {f"*/ /*{TAG_B}*/"[:63]: "x"},
    ),
    "b-in-final-line-comment": Case("", "'x'", "", f" -- /*{TAG_B}*/", f" -- /*{TAG_B}*/\n{A}", {}),
    "nested-comments": Case(
        "", "'x'", "", f" /* outer /*{TAG_B}*/ */", f" /* outer /*{TAG_B}*/ */ {A}", {}
    ),
    # Readers skip a comment right after `*`; it is in the trailing run, so it is replaced.
    "returning-star-then-comment": Case(
        "", "'x'", " RETURNING *", f"/*{TAG_B}*/", f" {A}", {"writer": "alice", "body": "x"}
    ),
    "b-merged-with-traceparent": Case(
        "", "'x'", "", f" /*{TRACEPARENT},{TAG_B}*/", f" /*{TRACEPARENT}*/ {A}", {}
    ),
    "b-merged-with-escaped-route": Case(
        "", "'x'", "", f" /*route='O\\'Reilly',{TAG_B}*/", f" /*route='O\\'Reilly'*/ {A}", {}
    ),
    "duplicate-key": Case("", "'x'", "", f" /*{TAG_A},{TAG_B}*/", f" {A}", {}),
    "malformed-key": Case("", "'x'", "", " /*auditstream='!!!'*/", f" {A}", {}),
    # A's tag is not the final comment, so it moves to the end.
    "a-then-line-comment": Case("", "'x'", "", f" {A} -- x", f" -- x\n{A}", {}),
    # spec/transport.md, "Statements that already carry a tag": pairs outside the 4,096-character
    # tail MAY stay, since readers never extract them. The SDK removes them; both are accepted.
    "b-before-the-window": Case(
        "",
        "'x'",
        "",
        f" /*{TAG_B}*/" + " " * 5000,
        " " * 5000 + f" {A}",
        {},
        may_keep=f" /*{TAG_B}*/" + " " * 5000 + f" {A}",
    ),
    "b-in-a-long-statement": Case(
        f" /*{TAG_B}*/",
        "'" + "y" * 5000 + "'",
        " RETURNING body",
        "",
        f" {A}",
        {"body": "y" * 5000},
    ),
    # standard_conforming_strings (DESIGN 3.2: read from the reported parameter status). With
    # the setting off, `\'` escapes a quote: B is inside the literal, or after it.
    "scs-off-b-in-literal": Case(
        "",
        "'x'",
        f" RETURNING 'it\\'s */ /*{ESCAPED_B}*/'",
        "",
        f" {A}",
        {"?column?": f"it's */ /*{TAG_B}*/"},
    ),
    # Read with standard strings, `'it\'` would close the literal and `s' /*B*/` would end
    # inside a string, so B would stay in the trailing run.
    "scs-off-b-after-escaped-quote": Case(
        "", "'x'", " RETURNING 'it\\'s'", f" /*{TAG_B}*/", f" {A}", {"?column?": "it's"}
    ),
    # The reverse, with the setting on (every version): `'a\'` is a whole literal, so B ends
    # the statement and is replaced; read with backslash escapes, the text would end inside it.
    "scs-on-b-after-backslash": Case(
        "", "'x'", " RETURNING 'a\\'", f" /*{TAG_B}*/", f" {A}", {"?column?": "a\\"}
    ),
}


def allowed(prefix: str, case: Case) -> list[list[str]]:
    """The texts the server may receive for `case`, as `sent_query` lists."""
    return [[prefix + sent] for sent in (case.sent, case.may_keep) if sent is not None]


def sql_part(run: str, head: str, body: str, returning: str) -> str:
    return (
        f"INSERT{head} INTO note (run, writer, body) VALUES ('{run}', 'alice', {body}){returning}"
    )


def returned_row(cur: Any, row: Any) -> dict[str, Any]:
    names = [column.name for column in cur.description or ()]
    return dict(zip(names, row or (), strict=True))


def recorded(conn: Any) -> list[Any]:
    return [(actor, source) for actor, _, source in db.changes(conn)]


def test_tag_a_is_what_the_sdk_encodes() -> None:
    assert f"auditstream='{Scope.build(ALICE).encoded}'" == TAG_A


@pytest.mark.parametrize("driver", DRIVERS)
@pytest.mark.parametrize("name", CASES)
def test_scope_wins_sync(database: Database, name: str, driver: str) -> None:
    case = CASES[name]
    prefix = sql_part(str(uuid.uuid4()), case.head, case.body, case.returning)
    scs = not name.startswith("scs-off")
    conn = drivers.connect(driver, database.dsn)
    try:
        if not scs and database.pg_major >= SCS_OFF_REMOVED:
            with pytest.raises(drivers.errors(driver).FeatureNotSupported):
                drivers.run(conn, SCS_OFF)
            return
        if not scs:
            drivers.run(conn, SCS_OFF)
            assert conn.info.parameter_status("standard_conforming_strings") == "off"
        with audit.scope(ALICE):
            cur = drivers.run(conn, prefix + case.trailing)
        row = returned_row(cur, cur.fetchone()) if case.returning else {}
        assert db.sent_queries(conn) in allowed(prefix, case)
        assert recorded(conn) == [(ALICE, "comment")]
        assert {key: row[key] for key in case.returned} == case.returned
        assert db.rows(conn, PREPARED_TAGS) == [(0,)]
    finally:
        conn.close()


@pytest.mark.parametrize("name", CASES)
def test_scope_wins_async(database: Database, name: str) -> None:
    case = CASES[name]
    prefix = sql_part(str(uuid.uuid4()), case.head, case.body, case.returning)
    scs = not name.startswith("scs-off")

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
                assert conn.info.parameter_status("standard_conforming_strings") == "off"
            async with audit.scope(ALICE):
                cur = await conn.execute(prefix + case.trailing)
            row = returned_row(cur, await cur.fetchone()) if case.returning else {}
            sent = await fetch(
                conn,
                "SELECT query FROM sent_query WHERE xact_id = pg_current_xact_id() ORDER BY id",
            )
            changes = await fetch(
                conn,
                "SELECT actor, actor_source FROM auditstream.changes"
                " WHERE xact_id = pg_current_xact_id() ORDER BY id",
            )
            assert [r[0] for r in sent] in allowed(prefix, case)
            assert [tuple(r) for r in changes] == [(ALICE, "comment")]
            assert {key: row[key] for key in case.returned} == case.returned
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
    sql = sql_part(str(uuid.uuid4()), "", "'x'", "").replace("'alice'", "'bob'") + tail
    with AuditConnection.connect(database.dsn, prepare_threshold=0) as conn:
        for _ in range(3):
            conn.execute(sql, prepare=True)
        assert db.sent_queries(conn) == [sql] * 3
        assert recorded(conn) == [(BOB, "comment")] * 3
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
_LITERAL = st.one_of(  # (SQL, the value the server reads)
    _BAIT.map(lambda text: ("'" + text.replace("'", "''") + "'", text)),
    _BAIT.map(lambda text: ("E'\\'" + text.replace("'", "\\'") + "'", "'" + text)),
    _BAIT.map(lambda text: text.replace("$", "")).map(lambda text: (f"$q${text}$q$", text)),
)
_RETURNING = st.one_of(
    st.just(""),
    _LITERAL.map(lambda literal: f" RETURNING {literal[0]}"),
    _BAIT.map(lambda text: ' RETURNING id AS "c' + text.replace('"', "") + '"'),
    st.just(" RETURNING *"),
)
KEY = "auditstream="
#: Pairs other than `auditstream`, which the SDK must keep (spec/transport.md).
KEPT = [TRACEPARENT, "route='O\\'Reilly'", "route='x,auditstream='"]
_PAIR = st.sampled_from([TAG_A, TAG_B, KEY + "'!!!'", *KEPT])
_COMMENT = st.one_of(
    st.lists(_PAIR, min_size=1, max_size=3).map(lambda pairs: "/*" + ",".join(pairs) + "*/"),
    st.sampled_from(["/**/", f"/* outer /*{TAG_B}*/ */", f"/*note: {TAG_B}*/"]),
    _BAIT.map(lambda text: "-- " + text.replace("\n", "") + "\n"),
)
_BLANK = st.sampled_from(["", " ", "\n", "\t", ";", " ;\n"])


@st.composite
def adversarial(draw: st.DrawFn, run: str) -> tuple[str, str, str, int]:
    """`(prefix, trailing, value, b_may_stay)`: the SQL part the SDK must send byte for byte,
    the comment run after it, the `body` value its literals spell, and how many of B's tags in
    the run may stay: those in `--` comments and in comments that are not sqlcommenter
    comments (spec/transport.md, "Statements that already carry a tag")."""
    head = draw(st.sampled_from(["", f" /*{TAG_B}*/"]))
    literals = draw(st.lists(_LITERAL, min_size=1, max_size=3))
    body = " || ".join(sql for sql, _ in literals)
    prefix = sql_part(run, head, body, draw(_RETURNING))
    trailing = ""
    b_may_stay = 0
    for comment in draw(st.lists(_COMMENT, max_size=4)):
        trailing += draw(_BLANK) + comment
        if not comment.startswith("/*" + KEY) and not any(
            comment.startswith("/*" + pair) for pair in KEPT
        ):
            b_may_stay += comment.count(TAG_B)
    trailing += draw(_BLANK)
    if draw(st.booleans()):
        line = " -- " + draw(_BAIT).replace("\n", "")
        trailing += line
        b_may_stay += line.count(TAG_B)
    return prefix, trailing, "".join(value for _, value in literals), b_may_stay


@pytest.mark.parametrize("driver", DRIVERS)
def test_generated_statements_record_the_scope(database: Database, driver: str) -> None:
    run = str(uuid.uuid4())
    conn = drivers.connect(driver, database.dsn)
    try:

        @settings(
            max_examples=200,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow],
        )
        @given(adversarial(run))
        def send(statement: tuple[str, str, str, int]) -> None:
            prefix, trailing, value, b_may_stay = statement
            try:
                with audit.scope(ALICE):
                    drivers.run(conn, prefix + trailing)
                [sent] = db.sent_queries(conn)
                assert sent.startswith(prefix)
                # Unchanged is allowed when the final comment already carries A's tag
                # (spec/transport.md); the engine's record below says whether it does.
                assert sent == prefix + trailing or sent.endswith(A)
                run_sent = sent[len(prefix) :]  # the whole run is inside the 4,096-character tail
                for pair in KEPT:
                    assert run_sent.count(pair) == trailing.count(pair)
                # Exactly one auditstream key remains: A's, and no B, malformed or duplicate
                # pair outside the comments that may keep their text.
                assert run_sent.count(TAG_A) == 1
                assert run_sent.count(TAG_B) <= b_may_stay
                assert KEY + "'!!!'" not in run_sent
                assert recorded(conn) == [(ALICE, "comment")]
                assert db.rows(conn, "SELECT body FROM note WHERE run = %s", (run,)) == [(value,)]
                assert db.rows(conn, PREPARED_TAGS) == [(0,)]
            finally:
                conn.rollback()

        send()
    finally:
        conn.close()


# F-004 (audit proof): PostgreSQL rejects a statement that ends inside an unterminated string.
# Inside a scope whose encoded actor holds `--`, it must still be rejected: the tag's first quote
# must not close the string and turn the rest of the tag into SQL and a line comment. The SDK
# refuses it before anything is sent.
F004_ACTOR = {"type": "user", "id": "s\ufffd"}


@pytest.mark.parametrize("driver", DRIVERS)
def test_f004_unterminated_string_fails_inside_a_scope_as_outside(
    database: Database, driver: str
) -> None:
    assert "--" in Scope.build(F004_ACTOR).encoded
    run = str(uuid.uuid4())
    statement = f"INSERT INTO note (run, writer, body) SELECT '{run}', 's', 'abc"
    conn = drivers.connect(driver, database.dsn)
    try:
        with pytest.raises(drivers.errors(driver).SyntaxError):
            drivers.run(conn, statement)
        conn.rollback()
        with audit.scope(F004_ACTOR), pytest.raises(UnsupportedQueryError):
            drivers.run(conn, statement)
        # Nothing was sent: the transaction is still usable and holds no row.
        assert db.rows(conn, "SELECT body FROM note WHERE run = %s", (run,)) == []
    finally:
        conn.rollback()
        conn.close()
