"""`instrument_engine` against PostgreSQL (DESIGN 4): the pool's `connect` and `checkout` events
audit every DBAPI connection of the engine, including those opened before the call, and the
actor is the scope active when a statement runs. The behavior of ORM and Core paths is in
`test_sqlalchemy.py`."""

from __future__ import annotations

import os
import uuid
from typing import Any

import psycopg
import pytest
import sqlalchemy
from sqlalchemy import text

from auditstream import audit
from auditstream.sqlalchemy import instrument_engine
from tests.support import db
from tests.support.db import Database
from tests.support.drivers import DRIVERS, PREPARED_TAGS, engine

ALICE = {"type": "user", "id": "alice"}
INSERT = text("INSERT INTO note (run, writer, body) VALUES (:run, :writer, 'sa')")


def recorded(dbapi_connection: Any) -> list[str | None]:
    return [None if actor is None else actor["id"] for actor, _, _ in db.changes(dbapi_connection)]


def write_in_and_out_of_scope(connection: sqlalchemy.Connection) -> Any:
    """One write in ALICE's scope and one outside, in the connection's transaction; the DBAPI
    connection is returned to read what was recorded."""
    run = str(uuid.uuid4())
    with audit.scope(ALICE):
        connection.execute(INSERT, {"run": run, "writer": "alice"})
    connection.execute(INSERT, {"run": run, "writer": None})
    return connection.connection.dbapi_connection


@pytest.mark.parametrize("driver", DRIVERS)
def test_statements_carry_the_scope_active_when_they_run(database: Database, driver: str) -> None:
    sa_engine = instrument_engine(engine(driver, database.dsn))
    try:
        for _ in range(2):  # a new connection, then the same one checked out again
            with sa_engine.connect() as connection:
                dbapi_connection = write_in_and_out_of_scope(connection)
                assert recorded(dbapi_connection) == ["alice", None]
                assert db.rows(dbapi_connection, PREPARED_TAGS) == [(0,)]
                connection.rollback()
    finally:
        sa_engine.dispose()


@pytest.mark.parametrize("driver", DRIVERS)
def test_connections_opened_before_are_audited_at_checkout(database: Database, driver: str) -> None:
    sa_engine = engine(driver, database.dsn, pool_size=1, max_overflow=0)
    try:
        with sa_engine.connect() as connection:
            before = connection.connection.dbapi_connection
            write_in_and_out_of_scope(connection)
            assert recorded(before) == [None, None]  # not instrumented yet
            connection.rollback()
        instrument_engine(sa_engine)
        with sa_engine.connect() as connection:
            assert write_in_and_out_of_scope(connection) is before
            assert recorded(before) == ["alice", None]
            connection.rollback()
        raw = sa_engine.raw_connection()  # the DBAPI connection, checked out too
        try:
            with audit.scope(ALICE):
                raw.cursor().execute(
                    "INSERT INTO note (run, writer, body) VALUES (%s, 'alice', 'raw')",
                    (str(uuid.uuid4()),),
                )
            assert recorded(raw.dbapi_connection) == ["alice"]
            raw.rollback()
        finally:
            raw.close()
    finally:
        sa_engine.dispose()


def test_a_cursor_factory_given_to_the_driver_is_audited(database: Database) -> None:
    """SQLAlchemy documents `cursor_factory=ClientCursor` for psycopg 3; it stays audited."""
    sa_engine = instrument_engine(
        engine("psycopg", database.dsn, connect_args={"cursor_factory": psycopg.ClientCursor})
    )
    try:
        with sa_engine.connect() as connection:
            dbapi_connection = write_in_and_out_of_scope(connection)
            assert issubclass(dbapi_connection.cursor_factory, psycopg.ClientCursor)
            assert recorded(dbapi_connection) == ["alice", None]
            connection.rollback()
    finally:
        sa_engine.dispose()


def test_sqlalchemy_is_on_the_line_the_run_asks_for() -> None:
    """The gate and CI run the database tests on SQLAlchemy 2.0 and on 2.1, and set
    `AUDITSTREAM_TEST_SQLALCHEMY` to the line each run must use."""
    line = os.environ.get("AUDITSTREAM_TEST_SQLALCHEMY", "").strip()
    print(f"SQLAlchemy {sqlalchemy.__version__}")
    if line:
        assert line in ("2.0", "2.1"), f"AUDITSTREAM_TEST_SQLALCHEMY is {line!r}"
        assert sqlalchemy.__version__.startswith(f"{line}."), sqlalchemy.__version__
