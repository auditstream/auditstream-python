"""Concurrency on a shared, pooled SQLAlchemy engine, on psycopg 3 and psycopg2 (DESIGN 3.4
and 7): 64 threads, each in its own scope (every fourth without one), share an instrumented
engine with `pool_size=4`, through Core and through ORM sessions. No row may carry another
thread's actor, and a row written without a scope must carry none.

Each statement writes, in the same row, the actor ID it expects (`writer`); `db.misattributed`
checks every change of the test's `run`. The advisories of the TypeScript SDK: GHSA-48fr-5748-rm6m
(work queued on a pool ran under the wrong actor) is the scope entered before the checkout and
the pool-of-1 handover; GHSA-8x7w-74gw-268h (concurrent transactions batched together got the
wrong actor) is the multi-row batches (insertmanyvalues) sent by many threads at once.
"""

from __future__ import annotations

import random
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Engine, insert, text
from sqlalchemy.orm import Session

from auditstream.sqlalchemy import instrument_engine
from tests.support import db
from tests.support.db import Database
from tests.support.drivers import DRIVERS, PREPARED_TAGS, engine
from tests.support.load import actor_of, assert_attributed, in_threads, scope_of
from tests.support.orm import Note, note

pytestmark = pytest.mark.usefixtures("sqlalchemy_line")

THREADS = 64
STATEMENTS = 25
BATCH = 3  # rows of every fifth statement, sent as one executemany
SLEEP = text("SELECT pg_sleep(:sleep)")


def rows_of(statement: int) -> int:
    return BATCH if statement % 5 == 4 else 1


EXPECTED = THREADS * sum(rows_of(statement) for statement in range(STATEMENTS))


@pytest.fixture(params=DRIVERS)
def pooled(request: pytest.FixtureRequest, database: Database) -> Iterator[Engine]:
    """An instrumented engine of each driver, with a pool of 4 and no overflow."""
    sa_engine = instrument_engine(
        engine(request.param, database.dsn, pool_size=4, max_overflow=0, pool_timeout=60)
    )
    yield sa_engine
    sa_engine.dispose()


def values(run: str, writer: str | None, statement: int) -> list[dict[str, Any]]:
    return [{"run": run, "writer": writer, "body": str(statement)}] * rows_of(statement)


def assert_no_tag_prepared(source: Any) -> None:
    connection = source.connection() if isinstance(source, Session) else source
    assert db.rows(connection.connection.dbapi_connection, PREPARED_TAGS) == [(0,)]


def test_threads_share_a_pooled_engine_through_core(pooled: Engine) -> None:
    """The scope is entered before the checkout or after it: either way the actor is the one
    read when the statement runs."""
    run = str(uuid.uuid4())

    def work(worker: int) -> None:
        actor = actor_of(worker)
        writer = actor and actor["id"]
        rng = random.Random(worker)
        for statement in range(STATEMENTS):
            sleep = {"sleep": rng.uniform(0, 0.004)}
            rows = values(run, writer, statement)
            if statement % 2:
                with scope_of(actor), pooled.begin() as connection:
                    connection.execute(SLEEP, sleep)
                    connection.execute(insert(note), rows)
                    assert_no_tag_prepared(connection)
            else:
                with pooled.begin() as connection, scope_of(actor):
                    connection.execute(insert(note), rows)
                    connection.execute(SLEEP, sleep)

    in_threads(THREADS, work)
    assert_attributed(run, EXPECTED)


def test_threads_share_a_pooled_engine_through_sessions(pooled: Engine) -> None:
    """Objects are added outside or inside the scope; the flush, inside it, decides."""
    run = str(uuid.uuid4())

    def work(worker: int) -> None:
        actor = actor_of(worker)
        writer = actor and actor["id"]
        rng = random.Random(worker)
        for statement in range(STATEMENTS):
            notes = [Note(**row) for row in values(run, writer, statement)]
            with Session(pooled) as session:
                if statement % 2:
                    session.add_all(notes)
                    with scope_of(actor):
                        session.execute(SLEEP, {"sleep": rng.uniform(0, 0.004)})
                        session.commit()
                else:
                    with scope_of(actor):
                        session.add_all(notes)
                        session.flush()
                        assert_no_tag_prepared(session)
                        session.commit()

    in_threads(THREADS, work)
    assert_attributed(run, EXPECTED)


#: (holder, waiter) of the pool-of-1 handovers.
HANDOVERS = [
    (actor_of(1), actor_of(0)),  # scoped holder, unscoped waiter
    (actor_of(0), actor_of(2)),  # unscoped holder, scoped waiter
    (actor_of(3), actor_of(5)),  # two actors
]


@pytest.mark.parametrize("driver", DRIVERS)
def test_pool_of_one_hands_the_connection_to_a_waiter(database: Database, driver: str) -> None:
    """GHSA-48fr-5748-rm6m: a holder writes and releases its connection to a waiter that
    entered its own scope, or none, before checking out; each records its own scope."""
    run = str(uuid.uuid4())
    sa_engine = instrument_engine(engine(driver, database.dsn, pool_size=1, max_overflow=0))
    used: list[object] = []

    def handover(holder: dict[str, str] | None, waiter: dict[str, str] | None) -> None:
        held = threading.Event()

        def hold() -> None:
            with scope_of(holder), sa_engine.begin() as connection:
                used.append(connection.connection.dbapi_connection)
                held.set()
                time.sleep(0.05)  # the waiter queues on the pool meanwhile
                connection.execute(insert(note), values(run, holder and holder["id"], 0))

        def wait() -> None:
            assert held.wait(10)
            with scope_of(waiter), sa_engine.begin() as connection:
                used.append(connection.connection.dbapi_connection)
                connection.execute(insert(note), values(run, waiter and waiter["id"], 0))
                assert_no_tag_prepared(connection)

        in_threads(2, lambda worker: hold() if worker == 0 else wait())

    try:
        for holder, waiter in HANDOVERS:
            handover(holder, waiter)
    finally:
        sa_engine.dispose()
    assert len({id(conn) for conn in used}) == 1  # one connection, handed over each time
    assert_attributed(run, 2 * len(HANDOVERS))
