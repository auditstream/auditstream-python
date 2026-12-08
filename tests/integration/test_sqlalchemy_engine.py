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

from auditstream import SET_CONFIG_SQL, audit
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
# the connection, pool_pre_ping pings at checkout (after the pooled backend is terminated, the
# ping fails and the pool opens a new connection) and NullPool opens a new connection each time:
# no actor survives from one checkout to the next, none is bound at one.
POOLS: dict[str, dict[str, Any]] = {
    "queue-pre-ping": {"pool_size": 1, "max_overflow": 0, "pool_pre_ping": True},
    "null": {"poolclass": sqlalchemy.pool.NullPool},
}
BOB = {"type": "user", "id": "bob"}
ACTORS = {"alice": ALICE, "bob": BOB}
# With a timeout, pg_terminate_backend waits until the backend has exited (PostgreSQL 14+). Without
# it the checkout's ping could reach a backend still exiting: psycopg then reports "connection
# socket closed" on a connection it does not mark closed, and SQLAlchemy's do_ping hides the
# disconnect behind a ProgrammingError when it restores autocommit, so pre-ping replaces nothing.
TERMINATE = (
    "SELECT pg_terminate_backend(pid, 10000) FROM pg_stat_activity"
    " WHERE datname = current_database() AND pid <> pg_backend_pid()"
    " AND backend_type = 'client backend'"
)


@pytest.mark.parametrize("pool", POOLS)
@pytest.mark.parametrize("driver", DRIVERS)
def test_f023_pools_carry_no_actor_between_checkouts(
    database: Database, driver: str, pool: str
) -> None:
    """Through PgBouncer the client's link to it survives the terminated backend, so pre-ping has
    nothing to replace there and the leg checks attribution only; direct, the pid changes."""
    run = str(uuid.uuid4())
    pids: list[int] = []
    sa_engine = instrument_engine(engine(driver, database.dsn, **POOLS[pool]))
    try:
        for writer in ("alice", None, "bob", None, "alice"):
            if writer == "bob":  # the pooled backend dies; pre-ping replaces it at checkout
                with db.connect(database.direct_dsn, autocommit=True) as admin:
                    exited = [row[0] for row in admin.execute(TERMINATE)]
                assert all(exited), "a terminated backend had not exited after 10 s"
            with sa_engine.connect() as connection:
                pids.append(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
                if writer is None:
                    connection.execute(INSERT, {"run": run, "writer": None})
                else:
                    with audit.scope(ACTORS[writer]):
                        connection.execute(INSERT, {"run": run, "writer": writer})
                connection.commit()
            with audit.scope(BOB), sa_engine.connect():
                pass  # a checkout under a scope binds nothing for the next one
    finally:
        sa_engine.dispose()
    with db.connect(database.dsn) as conn:
        assert db.misattributed(conn, run, 5, ACTORS.__getitem__) == []
    if pool == "queue-pre-ping" and database.pooler == "none":
        assert pids[0] == pids[1] != pids[2] == pids[4]  # reused, replaced once, reused


@pytest.mark.parametrize("reset", ["rollback", None])
@pytest.mark.parametrize("driver", DRIVERS)
def test_f023_reset_on_return_ends_the_actor_of_a_returned_transaction(
    database: Database, driver: str, reset: str | None
) -> None:
    """A connection goes back to the pool with its transaction open, holding SET_CONFIG_SQL and
    a tagged write. Reset on return (SQLAlchemy's default, "rollback") ends it, so the next
    checkout records its own actors; without it, the next user writes as the previous actor."""
    run = str(uuid.uuid4())
    options = {"pool_size": 1, "max_overflow": 0, "pool_reset_on_return": reset}
    sa_engine = instrument_engine(engine(driver, database.dsn, **options))
    try:
        with audit.scope(ALICE):
            raw = sa_engine.raw_connection()  # no Connection to roll back on close
            cur = raw.cursor()
            cur.execute(SET_CONFIG_SQL, (audit.set_config_value(),))
            cur.execute("INSERT INTO note (run, writer, body) VALUES (%s, 'alice', 'sa')", (run,))
            raw.close()  # back to the pool, transaction still open
        with sa_engine.connect() as connection:
            connection.execute(INSERT, {"run": run, "writer": None})
            with audit.scope(BOB):
                connection.execute(INSERT, {"run": run, "writer": "bob"})
            connection.commit()
    finally:
        sa_engine.dispose()
    with db.connect(database.dsn) as conn:
        if reset == "rollback":
            assert db.misattributed(conn, run, 2, ACTORS.__getitem__) == []
        else:  # the hazard reset on return prevents: the next user's writes record alice
            found = db.rows(
                conn,
                "SELECT after->>'writer', actor->>'id', actor_source FROM auditstream.changes"
                " WHERE table_name = 'note' AND after->>'run' = %s ORDER BY id",
                (run,),
            )
            assert found == [
                ("alice", "alice", "set_config"),
                (None, "alice", "set_config"),
                ("bob", "alice", "set_config"),
            ]
