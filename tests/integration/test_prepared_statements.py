"""Prepared statement proof (DESIGN 3.2 and 7, the lesson of GHSA-48fr-5748-rm6m): a tagged
statement is never prepared on the server, on any pooled connection of an instrumented engine.

psycopg 3 runs at `prepare_threshold` 0 and at its default: the same tagged statement goes out
50 times on every connection of the pool, through `execute`, `executemany` and an ORM flush.
After each round, in the same transaction (PgBouncer in transaction mode keeps a server
connection only that long), `pg_prepared_statements` must hold no statement with a tag. The same
statements without a scope must still get prepared, which shows that the guard is not global.
psycopg2 never prepares on the server: none of its statements may show there. The gate scans the
server log for any prepared statement that carries a tag, too.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any

import pytest
import sqlalchemy
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import Connection, Engine, bindparam, insert, update
from sqlalchemy.orm import Session

from auditstream import audit
from auditstream.sqlalchemy import instrument_engine
from tests.support import db
from tests.support.db import Database
from tests.support.drivers import PREPARED_TAGS
from tests.support.orm import Note, note

pytestmark = pytest.mark.usefixtures("sqlalchemy_line")

ALICE = {"type": "user", "id": "alice"}
REPEATS = 50
UNTAGGED_REPEATS = 10  # above psycopg's default threshold of 5
POOL_SIZE = 3
PSYCOPG_DEFAULT_THRESHOLD = 5
PREPARED_ALL = "SELECT count(*) FROM pg_prepared_statements"
PREPARED_LIKE = "SELECT count(*) FROM pg_prepared_statements WHERE statement LIKE %s"
INSERT_RETURNING = insert(note).returning(note.c.id)
UPDATE_BY_ID = update(note).where(note.c.id == bindparam("note_id")).values(body=bindparam("b"))


@pytest.fixture(
    params=[("psycopg", 0), ("psycopg", None), ("psycopg2", None)],
    ids=["psycopg-threshold-0", "psycopg-threshold-default", "psycopg2"],
)
def pooled(
    request: pytest.FixtureRequest, database: Database
) -> Iterator[tuple[str, int | None, Engine]]:
    """An instrumented engine with a pool of `POOL_SIZE`; psycopg 3 at threshold 0, or with
    `prepare_threshold` left out (`None` here means "not given", not "never prepare")."""
    driver, threshold = request.param
    connect_args: dict[str, Any] = conninfo_to_dict(database.dsn)
    if threshold is not None:
        connect_args["prepare_threshold"] = threshold
    sa_engine = instrument_engine(
        sqlalchemy.create_engine(
            f"postgresql+{driver}://",
            connect_args=connect_args,
            pool_size=POOL_SIZE,
            max_overflow=0,
        )
    )
    yield driver, threshold, sa_engine
    sa_engine.dispose()


def write(connection: Connection, run: str, writer: str | None) -> None:
    """One round on `connection`: an `execute`, an `executemany` and an ORM flush, each with
    the same text every round (the run and the writer travel as parameters)."""
    values = {"run": run, "writer": writer, "body": run}
    note_id = connection.execute(INSERT_RETURNING, values).scalar_one()
    connection.execute(UPDATE_BY_ID, [{"note_id": note_id, "b": f"{run}-{b}"} for b in "xy"])
    session = Session(bind=connection)
    session.add(Note(run=run, writer=writer, body=run))
    session.flush()
    session.close()


def prepared_like(dbapi_connection: Any, fragment: str) -> int:
    """How many server-side prepared statements of this connection contain `fragment`. The
    pattern is a parameter, so that this query never matches its own text."""
    return int(db.rows(dbapi_connection, PREPARED_LIKE, (f"%{fragment}%",))[0][0])


def prove(driver: str, threshold: int | None, connection: Connection, pooler: str) -> None:
    run = str(uuid.uuid4())
    dbapi_connection: Any = connection.connection.dbapi_connection
    if driver == "psycopg":
        threshold = PSYCOPG_DEFAULT_THRESHOLD if threshold is None else threshold
        assert dbapi_connection.prepare_threshold == threshold
    try:
        for _ in range(REPEATS):
            with audit.scope(ALICE):
                write(connection, run, "alice")
            assert db.rows(dbapi_connection, PREPARED_TAGS) == [(0,)]
        for _ in range(UNTAGGED_REPEATS):
            write(connection, run, None)
        assert db.rows(dbapi_connection, PREPARED_TAGS) == [(0,)]
        if driver == "psycopg":
            # The executemany guard gave the threshold back, and the untagged insert, update
            # and flush were prepared: the guard never stopped preparation for the connection.
            assert dbapi_connection.prepare_threshold == threshold
            assert prepared_like(dbapi_connection, "INSERT INTO note") >= 1
            assert prepared_like(dbapi_connection, "UPDATE note") >= 1
        else:
            # psycopg2 sends the parameters inline, so every text it sent holds the run.
            assert prepared_like(dbapi_connection, run) == 0
            if pooler == "none":  # through PgBouncer, other clients share the server connection
                assert db.rows(dbapi_connection, PREPARED_ALL) == [(0,)]
        expected = 4 * (REPEATS + UNTAGGED_REPEATS)
        assert db.misattributed(dbapi_connection, run, expected, lambda _: ALICE) == []
    finally:
        connection.rollback()


def test_no_tagged_statement_is_prepared_on_any_pooled_connection(
    pooled: tuple[str, int | None, Engine], database: Database
) -> None:
    driver, threshold, sa_engine = pooled
    with ExitStack() as stack:
        # Every connection of the pool is checked out at once, so that each one is proved.
        connections = [stack.enter_context(sa_engine.connect()) for _ in range(POOL_SIZE)]
        assert len({id(c.connection.dbapi_connection) for c in connections}) == POOL_SIZE
        for connection in connections:
            prove(driver, threshold, connection, database.pooler)
