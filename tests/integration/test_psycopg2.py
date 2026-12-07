"""The psycopg2 integration (DESIGN 3.3) against PostgreSQL: every call kind is tagged with the
scope read when it is called, `callproc` and `copy_from` send psycopg2's own text with the tag
after it, and nothing is ever prepared on the server."""

from __future__ import annotations

import io
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg2
import pytest
from psycopg2 import extras, sql
from psycopg2.pool import ThreadedConnectionPool

from auditstream import Scope, audit
from auditstream.psycopg2 import AuditConnection, AuditCursor, connect, instrument
from auditstream.transport import retag_sql
from tests.support import db
from tests.support.db import Database
from tests.support.drivers import PREPARED_TAGS

ALICE = {"type": "user", "id": "alice"}
INSERT = "INSERT INTO note (run, writer, body) VALUES (%s, %s, 'é')"
# The function runs its INSERT inside the statement that calls it, whose text the reader reads.
ADD_NOTE = (
    "CREATE FUNCTION pg_temp.add_note(r text, w text) RETURNS bigint LANGUAGE sql"
    " AS $$ INSERT INTO note (run, writer, body) VALUES (r, w, 'f') RETURNING id $$"
)


def tagged(text: str | bytes) -> str:
    """`text` as the SDK sends it inside ALICE's scope."""
    return retag_sql(text if isinstance(text, str) else text.decode(), Scope.build(ALICE))


def recorded(conn: Any) -> list[str | None]:
    return [None if actor is None else actor["id"] for actor, _, _ in db.changes(conn)]


@pytest.fixture
def conn(database: Database) -> Iterator[Any]:
    connection = connect(database.dsn)
    yield connection
    connection.rollback()
    assert db.rows(connection, PREPARED_TAGS) == [(0,)]
    connection.close()


@pytest.mark.parametrize("kind", ["str", "bytes", "composed"])
def test_execute_tags_every_query_kind(conn: Any, kind: str) -> None:
    run = str(uuid.uuid4())
    query: Any = {
        "str": INSERT,
        "bytes": INSERT.encode(),
        "composed": sql.SQL("INSERT INTO {} (run, writer, body) VALUES (%s, %s, 'é')").format(
            sql.SQL("note")
        ),
    }[kind]
    cur = conn.cursor()
    with audit.scope(ALICE):
        cur.execute(query, (run, "alice"))
    cur.execute(query, (run, None))
    expected = f"INSERT INTO note (run, writer, body) VALUES ('{run}', %s, 'é')"
    assert db.sent_queries(conn) == [tagged(expected % "'alice'"), expected % "NULL"]
    assert recorded(conn) == ["alice", None]


def test_executemany_tags_the_query_once(conn: Any) -> None:
    run = str(uuid.uuid4())
    with audit.scope(ALICE):
        conn.cursor().executemany(INSERT, [(run, "alice")] * 3)
    assert db.sent_queries(conn) == [tagged(INSERT % (f"'{run}'", "'alice'"))] * 3
    assert recorded(conn) == ["alice"] * 3


@pytest.mark.parametrize("named", [False, True])
def test_callproc_sends_psycopg2_text_with_the_tag(conn: Any, named: bool) -> None:
    run = str(uuid.uuid4())
    cur = conn.cursor()
    cur.execute(ADD_NOTE)
    args: Any = {"w": None, "r": run} if named else [run, None]
    returned = None if named else args  # what psycopg2 returns
    assert cur.callproc("pg_temp.add_note", args) == returned  # outside a scope: psycopg2's own
    own = cur.query.decode()
    assert own.startswith('SELECT * FROM pg_temp.add_note("w":=NULL' if named else "SELECT *")
    args = {"w": "alice", "r": run} if named else [run, "alice"]
    returned = None if named else args
    with audit.scope(ALICE):
        assert cur.callproc("pg_temp.add_note", args) == returned
    assert cur.query.decode() == tagged(own.replace("NULL", "'alice'"))
    assert cur.fetchone() is not None
    assert recorded(conn) == [None, "alice"]


def test_copy_from_and_copy_expert_are_tagged_and_copy_to_is_not(conn: Any) -> None:
    run = str(uuid.uuid4())
    cur = conn.cursor()
    options: dict[str, Any] = {"sep": "'", "null": "\\N", "columns": ["run", "writer", "body"]}
    cur.copy_from(io.StringIO(f"{run}'\\N'x\n"), "note", **options)
    own = cur.query.decode()
    with audit.scope(ALICE):
        cur.copy_from(io.StringIO(f"{run}'alice'x\n"), "note", **options)
        assert cur.query.decode() == tagged(own)
        copy = sql.SQL("COPY {} (run, writer) FROM STDIN").format(sql.Identifier("note"))
        cur.copy_expert(copy, io.StringIO(f"{run}\talice\n"))
        cur.copy_to(io.StringIO(), "note", columns=["run"])
        assert b"auditstream" not in cur.query
    assert recorded(conn) == [None, "alice", "alice"]


def test_execute_batch_and_execute_values_tag_each_page(conn: Any) -> None:
    run = str(uuid.uuid4())
    cur = conn.cursor()
    with audit.scope(ALICE):
        extras.execute_batch(cur, INSERT, [(run, "alice")] * 5, page_size=2)
        rows = extras.execute_values(
            cur,
            "INSERT INTO note (run, writer) VALUES %s RETURNING writer",
            [(run, "alice")] * 5,
            page_size=2,
            fetch=True,
        )
    assert rows == [("alice",)] * 5
    sent = db.sent_queries(conn)
    assert len(sent) == 5 + 3  # each batch statement reads the joined text of its page
    assert all(text == tagged(text.rsplit(" /*", 1)[0]) for text in sent)
    assert recorded(conn) == ["alice"] * 10


def test_named_cursors_are_not_tagged(conn: Any) -> None:
    with audit.scope(ALICE):
        cur = conn.cursor(name="reader")
        cur.execute("SELECT 1")
        assert cur.fetchall() == [(1,)]
    assert b"auditstream" not in cur.query


def test_cursor_factories_stay_audited(database: Database) -> None:
    audited = AuditConnection(database.dsn)
    assert isinstance(audited.cursor(cursor_factory=extras.RealDictCursor), AuditCursor)
    audited.cursor_factory = extras.DictCursor
    cur = audited.cursor()
    assert isinstance(cur, extras.DictCursor)
    assert isinstance(cur, AuditCursor)
    assert isinstance(audited.cursor("named"), AuditCursor)
    audited.close()
    plain = psycopg2.connect(database.dsn, cursor_factory=extras.RealDictCursor)
    assert instrument(instrument(plain)) is plain
    run = str(uuid.uuid4())
    with audit.scope(ALICE):
        cur = plain.cursor()
        cur.execute(INSERT + " RETURNING writer", (run, "alice"))
    assert isinstance(cur, extras.RealDictCursor)
    assert isinstance(cur, AuditCursor)
    assert cur.fetchone() == {"writer": "alice"}
    assert recorded(plain) == ["alice"]
    plain.close()


def test_a_pool_hands_out_audited_connections(database: Database) -> None:
    run = str(uuid.uuid4())
    pool = ThreadedConnectionPool(1, 2, database.dsn, connection_factory=AuditConnection)
    try:
        conn = pool.getconn()
        with audit.scope(ALICE):
            conn.cursor().execute(INSERT, (run, "alice"))
        assert recorded(conn) == ["alice"]
        conn.rollback()
        pool.putconn(conn)
    finally:
        pool.closeall()


#: psycopg2's connection classes that choose their own cursor class, that class, and the row
#: it gives for `RETURNING writer`.
OWN_CURSORS: dict[str, tuple[Any, Any, Any]] = {
    "dict": (extras.DictConnection, extras.DictCursor, ["alice"]),
    "real-dict": (extras.RealDictConnection, extras.RealDictCursor, {"writer": "alice"}),
    "named-tuple": (extras.NamedTupleConnection, extras.NamedTupleCursor, ("alice",)),
    "logging": (extras.LoggingConnection, extras.LoggingCursor, ("alice",)),
}


@pytest.mark.parametrize("how", ["connect", "instrument"])
@pytest.mark.parametrize("name", OWN_CURSORS)
def test_connections_keep_their_own_cursor_class(database: Database, name: str, how: str) -> None:
    """The cursor class such a connection picks is wrapped, not replaced by a plain cursor."""
    factory, cursor_class, row = OWN_CURSORS[name]
    log = io.StringIO()
    if how == "connect":
        conn: Any = connect(database.dsn, connection_factory=factory)
    else:
        conn = psycopg2.connect(database.dsn, connection_factory=factory)
    if name == "logging":
        conn.initialize(log)  # LoggingConnection makes no cursor before this
    if how == "instrument":
        assert instrument(instrument(conn)) is conn
    run = str(uuid.uuid4())
    try:
        for cur in (conn.cursor(), conn.cursor("named")):
            assert isinstance(cur, cursor_class)
            assert isinstance(cur, AuditCursor)
        with audit.scope(ALICE):
            cur = conn.cursor()
            cur.execute(INSERT + " RETURNING writer", (run, "alice"))
        assert cur.fetchone() == row
        if name == "logging":
            sent = tagged(INSERT % (f"'{run}'", "'alice'") + " RETURNING writer")
            assert log.getvalue() == sent + "\n"
        assert recorded(conn) == ["alice"]
    finally:
        conn.close()


def test_connect_takes_the_factory_positionally(database: Database) -> None:
    """S-049: `connect` has psycopg2's signature, `connect(dsn, connection_factory, ...)`."""
    conn: Any = connect(database.dsn, extras.RealDictConnection)
    run = str(uuid.uuid4())
    try:
        assert isinstance(conn, extras.RealDictConnection)
        assert isinstance(conn, AuditConnection)
        with audit.scope(ALICE):
            cur = conn.cursor()
            cur.execute(INSERT + " RETURNING writer", (run, "alice"))
        assert isinstance(cur, AuditCursor)
        assert cur.fetchone() == {"writer": "alice"}
        assert recorded(conn) == ["alice"]
    finally:
        conn.close()


TAG_B = retag_sql("", Scope.build({"type": "user", "id": "bob"})).strip()
#: Parameter values that look like a tag, or like the end of a literal or comment.
BAIT = [
    f"x */ {TAG_B}",
    f"' {TAG_B} --",
    f"\\' {TAG_B}",
    f"$$ */ {TAG_B} $$",
    f"\n-- {TAG_B}",
]
VALUES = "INSERT INTO note (run, writer, body) VALUES %s"


@pytest.mark.parametrize("scs", ["on", "off"])
@pytest.mark.parametrize("method", ["execute", "executemany", "execute_batch", "execute_values"])
def test_parameters_never_override_the_scope(
    database: Database, conn: Any, method: str, scs: str
) -> None:
    """psycopg2 merges values into the text before the tag is added (`mogrify` in `execute`,
    `execute_batch`, `execute_values`) or after (`executemany`): whatever a value holds, ALICE
    is recorded and the value is stored as it was (spec/transport.md, "Statements that already
    carry a tag")."""
    cur = conn.cursor()
    if scs == "off" and database.pg_major >= 19:  # PostgreSQL 19 refuses the setting
        with pytest.raises(psycopg2.errors.FeatureNotSupported):
            cur.execute("SET LOCAL standard_conforming_strings = off")
        return
    cur.execute(f"SET LOCAL standard_conforming_strings = {scs}")
    run = str(uuid.uuid4())
    rows = [(run, "alice", value) for value in BAIT]
    insert = "INSERT INTO note (run, writer, body) VALUES (%s, %s, %s)"
    with audit.scope(ALICE):
        if method == "execute":
            for row in rows:
                cur.execute(insert, row)
        elif method == "executemany":
            cur.executemany(insert, rows)
        elif method == "execute_batch":
            extras.execute_batch(cur, insert, rows, page_size=2)
        else:
            extras.execute_values(cur, VALUES, rows, page_size=2)
    assert all(text.endswith(tagged("")) for text in db.sent_queries(conn))
    assert recorded(conn) == ["alice"] * len(BAIT)
    stored = db.rows(conn, "SELECT body FROM note WHERE run = %s ORDER BY id", (run,))
    assert stored == [(value,) for value in BAIT]
