"""`instrument_engine` against PostgreSQL (DESIGN 4): the pool's `connect` and `checkout` events
audit every DBAPI connection of the engine, including those opened before the call, and the
actor is the scope active when a statement runs. The behavior of ORM and Core paths is in
`test_sqlalchemy.py`."""

from __future__ import annotations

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

pytestmark = pytest.mark.usefixtures("sqlalchemy_line")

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


def test_sqlalchemy_is_on_the_line_the_run_asks_for(sqlalchemy_line: str) -> None:
    """The `sqlalchemy_line` fixture fails a run on the wrong SQLAlchemy line; every SQLAlchemy
    database test uses it."""
    assert sqlalchemy_line == sqlalchemy.__version__


# F-023 (item 308-27): pools other than the default QueuePool. Each checkout commits and returns
# the connection (reset on return runs), pool_pre_ping pings at checkout and NullPool opens a new
# connection each time: no actor survives from one checkout to the next, none is bound at one.
POOLS: dict[str, dict[str, Any]] = {
    "queue-pre-ping": {"pool_size": 1, "max_overflow": 0, "pool_pre_ping": True},
    "queue-reset-rollback": {"pool_size": 1, "max_overflow": 0, "pool_reset_on_return": "rollback"},
    "null": {"poolclass": sqlalchemy.pool.NullPool},
}
BOB = {"type": "user", "id": "bob"}


@pytest.mark.parametrize("pool", POOLS)
@pytest.mark.parametrize("driver", DRIVERS)
def test_f023_pools_carry_no_actor_between_checkouts(
    database: Database, driver: str, pool: str
) -> None:
    run = str(uuid.uuid4())
    actors = {"alice": ALICE, "bob": BOB}
    sa_engine = instrument_engine(engine(driver, database.dsn, **POOLS[pool]))
    try:
        for writer in ("alice", None, "bob", None, "alice"):
            with sa_engine.connect() as connection:
                if writer is None:
                    connection.execute(INSERT, {"run": run, "writer": None})
                else:
                    with audit.scope(actors[writer]):
                        connection.execute(INSERT, {"run": run, "writer": writer})
                connection.commit()
            with audit.scope(BOB), sa_engine.connect():
                pass  # a checkout under a scope binds nothing for the next one
    finally:
        sa_engine.dispose()
    with db.connect(database.dsn) as conn:
        assert db.misattributed(conn, run, 5, actors.__getitem__) == []
