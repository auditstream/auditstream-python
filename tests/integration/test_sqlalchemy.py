"""SQLAlchemy behavior on psycopg 3 and psycopg2 (DESIGN 4 and 7): every statement an
instrumented engine sends carries the scope active when it runs, whatever path SQLAlchemy takes
to the DBAPI cursor: ORM flushes, Core, `text()`, `exec_driver_sql`, savepoints, `executemany`,
insertmanyvalues, the ORM bulk operations and, on psycopg2, `execute_batch` and
`execute_values`.

Each test reads what was recorded (`auditstream.changes`) and sent (`sent_query`) inside the
transaction that wrote it, which works through PgBouncer in transaction mode too, and checks on
the same connection that no tagged statement was prepared: psycopg 3 connections of
`drivers.engine` prepare from the first execution.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from psycopg2 import extras
from sqlalchemy import Engine, bindparam, delete, insert, select, text, update
from sqlalchemy.orm import Session

from auditstream import Scope, audit
from auditstream.sqlalchemy import instrument_engine
from tests.support import db, tags
from tests.support.db import Database
from tests.support.drivers import DRIVERS, PREPARED_TAGS, engine
from tests.support.orm import Note, note

pytestmark = pytest.mark.usefixtures("sqlalchemy_line")

ALICE = {"type": "user", "id": "alice"}
BOB = {"type": "user", "id": "bob"}
CAROL = {"type": "service", "id": "carol"}
TAG_BOB = f"/*auditstream='{Scope.build(BOB).encoded}'*/"


@pytest.fixture(params=DRIVERS)
def sa_engine(request: pytest.FixtureRequest, database: Database) -> Iterator[Engine]:
    """An instrumented engine of each driver."""
    sa_engine = instrument_engine(engine(request.param, database.dsn))
    yield sa_engine
    sa_engine.dispose()


@pytest.fixture
def run() -> str:
    return str(uuid.uuid4())


def dbapi_connection(source: Any) -> Any:
    """The DBAPI connection of a SQLAlchemy `Connection` or `Session`, in its transaction."""
    connection = source.connection() if isinstance(source, Session) else source
    return connection.connection.dbapi_connection


def assert_recorded(source: Any, expected: list[str | None]) -> None:
    """The changes of the current transaction carry the actor IDs `expected`, in order; every
    text the server received holds at most one tag, exactly one when a scope was active; no
    tagged statement was prepared."""
    conn = dbapi_connection(source)
    changes = db.changes(conn)
    assert [None if actor is None else actor["id"] for actor, _, _ in changes] == expected
    assert {source for _, _, source in changes if source is not None} <= {"comment"}
    keys = [tags.auditstream_keys(query) for query in db.sent_queries(conn)]
    assert keys, "no write was sent"
    assert set(keys) <= ({0, 1} if None in expected else {1})
    assert db.rows(conn, PREPARED_TAGS) == [(0,)]


def note_values(run: str, writer: str | None, count: int) -> list[dict[str, Any]]:
    return [{"run": run, "writer": writer, "body": str(i)} for i in range(count)]


def test_orm_flushes_carry_the_scope_active_at_flush(sa_engine: Engine, run: str) -> None:
    """DESIGN 3.4: a write is attributed to the scope of the flush, not to the one active when
    an attribute was set; a query's autoflush counts as a flush."""
    with Session(sa_engine) as session:
        first = Note(run=run, writer="alice")
        with audit.scope(ALICE):
            session.add(first)
            session.flush()
        with audit.scope(BOB):
            first.body = "set in bob's scope"
        with audit.scope(CAROL):
            session.flush()
        with audit.scope(BOB):
            session.add(Note(run=run, writer="bob"))
            assert session.scalars(select(Note.id).where(Note.run == run)).all()  # autoflush
        session.add(Note(run=run))
        session.flush()
        with audit.scope(ALICE):
            session.delete(first)
            session.flush()
        assert_recorded(session, ["alice", "carol", "bob", None, "alice"])


def test_core_insert_update_delete(sa_engine: Engine, run: str) -> None:
    with sa_engine.connect() as connection:
        with audit.scope(ALICE):
            connection.execute(insert(note).values(run=run, writer="alice"))
        with audit.scope(BOB):
            connection.execute(update(note).where(note.c.run == run).values(body="b"))
        connection.execute(insert(note).values(run=run))
        with audit.scope(CAROL):
            connection.execute(delete(note).where(note.c.run == run))
        assert_recorded(connection, ["alice", "bob", None, "carol", "carol"])


def test_text_and_exec_driver_sql(sa_engine: Engine, run: str) -> None:
    """Inside a scope a tag for another actor already in the text is replaced; outside a scope
    it is kept (spec/transport.md, "Statements that already carry a tag")."""
    values = {"run": run}
    with sa_engine.connect() as connection:
        with audit.scope(ALICE):
            connection.execute(text("INSERT INTO note (run) VALUES (:run)"), values)
            connection.execute(text(f"INSERT INTO note (run) VALUES (:run) {TAG_BOB}"), values)
            connection.exec_driver_sql("INSERT INTO note (run) VALUES (%(run)s)", values)
            connection.exec_driver_sql(f"INSERT INTO note (run) VALUES (%(run)s) {TAG_BOB}", values)
        connection.exec_driver_sql(f"INSERT INTO note (run) VALUES (%(run)s) {TAG_BOB}", values)
        connection.execute(text("INSERT INTO note (run) VALUES (:run)"), values)
        assert_recorded(connection, ["alice", "alice", "alice", "alice", "bob", None])


def test_nested_scopes_across_statements_in_one_transaction(sa_engine: Engine, run: str) -> None:
    statement = insert(note).values(run=run)
    with sa_engine.connect() as connection, connection.begin():
        with audit.scope(ALICE):
            connection.execute(statement)
            with audit.scope(BOB):
                connection.execute(statement)
                with audit.scope(CAROL):
                    connection.execute(statement)
                connection.execute(statement)
            connection.execute(statement)
        connection.execute(statement)
        assert_recorded(connection, ["alice", "bob", "carol", "bob", "alice", None])


def test_core_savepoints_commit_and_roll_back(sa_engine: Engine, run: str) -> None:
    statement = insert(note).values(run=run)
    with sa_engine.connect() as connection, connection.begin():
        with audit.scope(ALICE):
            connection.execute(statement)
            with audit.scope(BOB), connection.begin_nested():
                connection.execute(statement)
            savepoint = connection.begin_nested()
            with audit.scope(CAROL):
                connection.execute(statement)
            savepoint.rollback()
            connection.execute(statement)
        with connection.begin_nested():
            connection.execute(statement)
        assert_recorded(connection, ["alice", "bob", "alice", None])


def test_orm_savepoints_commit_and_roll_back(sa_engine: Engine, run: str) -> None:
    with Session(sa_engine) as session:
        with audit.scope(ALICE):
            session.add(Note(run=run, writer="alice"))
            # begin_nested() flushes ALICE's note first, in ALICE's scope.
            with session.begin_nested(), audit.scope(BOB):
                session.add(Note(run=run, writer="bob"))
                session.flush()
            savepoint = session.begin_nested()
            with audit.scope(CAROL):
                session.add(Note(run=run, writer="carol"))
                session.flush()
            savepoint.rollback()
        session.add(Note(run=run))
        session.flush()
        assert_recorded(session, ["alice", "bob", None])


def test_executemany(sa_engine: Engine, run: str) -> None:
    """Several parameter sets: an `UPDATE` goes to the cursor's `executemany`, an `INSERT`
    without `RETURNING` to `executemany` or insertmanyvalues, depending on the dialect."""
    with sa_engine.connect() as connection:
        with audit.scope(ALICE):
            connection.execute(insert(note), note_values(run, "alice", 5))
        ids = connection.scalars(select(note.c.id).where(note.c.run == run)).all()
        change = update(note).where(note.c.id == bindparam("b_id")).values(body=bindparam("body"))
        with audit.scope(BOB):
            connection.execute(change, [{"b_id": i, "body": "b"} for i in ids])
        connection.execute(change, [{"b_id": i, "body": "none"} for i in ids])
        assert_recorded(connection, ["alice"] * 5 + ["bob"] * 5 + [None] * 5)


def test_insertmanyvalues_with_returning(sa_engine: Engine, run: str) -> None:
    """insertmanyvalues sends one `INSERT … VALUES … RETURNING` per page, each through the
    cursor's `execute` and tagged."""
    with sa_engine.connect() as connection:
        paged = connection.execution_options(insertmanyvalues_page_size=10)
        with audit.scope(ALICE):
            result = paged.execute(insert(note).returning(note.c.id), note_values(run, "a", 35))
        assert len(result.all()) == 35
        assert len(db.sent_queries(dbapi_connection(connection))) == 4
        assert_recorded(connection, ["alice"] * 35)


def test_orm_bulk_operations(sa_engine: Engine, run: str) -> None:
    with Session(sa_engine) as session:
        with audit.scope(ALICE):
            session.bulk_save_objects([Note(run=run, writer="alice") for _ in range(3)])
        ids = session.scalars(select(Note.id).where(Note.run == run).order_by(Note.id)).all()
        with audit.scope(BOB):
            session.bulk_update_mappings(Note, [{"id": i, "body": "bob"} for i in ids])
        with audit.scope(CAROL):
            session.scalars(insert(Note).returning(Note.id), note_values(run, "carol", 3)).all()
        session.execute(insert(Note), note_values(run, None, 2))
        with audit.scope(ALICE):
            session.execute(update(Note), [{"id": i, "body": "alice"} for i in ids])
        assert_recorded(
            session, ["alice"] * 3 + ["bob"] * 3 + ["carol"] * 3 + [None] * 2 + ["alice"] * 3
        )


def test_psycopg2_execute_batch_and_execute_values(database: Database, run: str) -> None:
    """psycopg2 only: `executemany_mode="values_plus_batch"` sends an `UPDATE` with many
    parameter sets through `extras.execute_batch`, one joined text per page, each tagged once;
    `execute_values` and `execute_batch` on `raw_connection()` are tagged too (DESIGN 3.3)."""
    sa_engine = instrument_engine(
        engine("psycopg2", database.dsn, executemany_mode="values_plus_batch")
    )
    try:
        with sa_engine.connect() as connection:
            with audit.scope(ALICE):
                connection.execute(insert(note), note_values(run, "alice", 4))
            ids = connection.scalars(select(note.c.id).where(note.c.run == run)).all()
            change = update(note).where(note.c.id == bindparam("b_id"))
            with audit.scope(BOB):
                connection.execute(change.values(body="b"), [{"b_id": i} for i in ids])
            assert_recorded(connection, ["alice"] * 4 + ["bob"] * 4)
        raw = sa_engine.raw_connection()
        try:
            cur = raw.cursor()
            with audit.scope(CAROL):
                extras.execute_values(
                    cur, "INSERT INTO note (run) VALUES %s", [(run,)] * 5, page_size=2
                )
                extras.execute_batch(
                    cur, "INSERT INTO note (run) VALUES (%s)", [(run,)] * 3, page_size=2
                )
            assert [actor["id"] for actor, _, _ in db.changes(raw.dbapi_connection)] == [
                "carol"
            ] * 8
            sent = db.sent_queries(raw.dbapi_connection)
            # Pages of 2: 3 texts of execute_values, then 2 texts holding 3 statements.
            assert len(sent) == 3 + 3
            assert {tags.auditstream_keys(query) for query in sent} == {1}
            raw.rollback()
        finally:
            raw.close()
    finally:
        sa_engine.dispose()
