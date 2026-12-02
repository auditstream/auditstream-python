"""Concurrency under load with psycopg 3 and psycopg2 (DESIGN 3.4 and 7): no statement is
recorded with another caller's actor, and a statement sent with no scope is recorded with none.

Each statement writes, in the same row, the actor ID it expects (`writer`, NULL without a
scope); `db.misattributed` then checks every change of the test's `run` (DESIGN 7). The
advisories of the TypeScript SDK each have a test here: GHSA-48fr-5748-rm6m (work queued on a
pool ran under the wrong actor; tagged prepared statements leaked) and GHSA-8x7w-74gw-268h
(concurrent transactions batched together got the wrong actor).
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from psycopg2 import extras
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from auditstream import audit
from auditstream.psycopg import AsyncAuditConnection, AuditConnection, _guards
from tests.support import db, drivers
from tests.support.db import Database
from tests.support.drivers import DRIVERS

INSERT = "INSERT INTO note (run, writer, body) VALUES (%s, %s, 'x')"
SLOW_INSERT = "INSERT INTO note (run, writer, body) SELECT %s, %s, 'x' FROM pg_sleep(%s)"
PREPARED_TAGS = (
    "SELECT count(*) FROM pg_prepared_statements"
    " WHERE statement LIKE '%' || 'auditstream' || '=' || '%'"
)
THREADS = 64
STATEMENTS = 25


def actor_of(worker: int) -> dict[str, str] | None:
    """One actor per worker; every fourth worker runs without a scope."""
    return None if worker % 4 == 0 else {"type": "user", "id": f"user-{worker}"}


def scope_of(actor: dict[str, str] | None) -> Any:
    """A scope for `actor`, or none; usable with `with` and `async with`."""
    return contextlib.nullcontext() if actor is None else audit.scope(actor)


def full_actor(writer: str) -> dict[str, str]:
    """The whole actor a statement that wrote `writer` must record, not only its `id`."""
    return {"type": "service" if writer.startswith("job-") else "user", "id": writer}


def in_threads(count: int, work: Callable[[int], None]) -> None:
    """Run `work(0)` to `work(count - 1)` at once, each in its own thread; re-raise failures."""
    start = threading.Barrier(count)

    def started(worker: int) -> None:
        start.wait()
        work(worker)

    with ThreadPoolExecutor(max_workers=count) as executor:
        for future in [executor.submit(started, worker) for worker in range(count)]:
            future.result()


def assert_attributed(run: str, expected: int) -> None:
    with db.connect() as conn:
        assert db.misattributed(conn, run, expected, full_actor) == []


@pytest.mark.parametrize("driver", DRIVERS)
def test_threads_share_a_pool(database: Database, driver: str) -> None:
    """64 threads, 25 statements each, on a pool of 4, with random `pg_sleep`. The scope is entered
    before the checkout or after it: either way the actor is the one read at `execute`."""
    run = str(uuid.uuid4())
    pool = drivers.pool(driver, database.dsn, 4)

    def work(worker: int) -> None:
        actor = actor_of(worker)
        writer = actor and actor["id"]
        rng = random.Random(worker)
        for statement in range(STATEMENTS):
            params = (run, writer, rng.uniform(0, 0.004))
            if statement % 2:
                with scope_of(actor), pool.connection() as conn:
                    drivers.run(conn, SLOW_INSERT, params)
            else:
                with pool.connection() as conn, scope_of(actor):
                    drivers.run(conn, SLOW_INSERT, params)

    with pool:
        in_threads(THREADS, work)
    assert_attributed(run, THREADS * STATEMENTS)


def test_tasks_share_an_async_pool(database: Database) -> None:
    run = str(uuid.uuid4())

    async def work(pool: AsyncConnectionPool[Any], worker: int) -> None:
        actor = actor_of(worker)
        writer = actor and actor["id"]
        rng = random.Random(worker)
        for statement in range(STATEMENTS):
            await asyncio.sleep(rng.uniform(0, 0.002))
            params = (run, writer, rng.uniform(0, 0.004))
            if statement % 2:
                async with scope_of(actor), pool.connection() as conn:
                    await conn.execute(SLOW_INSERT, params)
            else:
                async with pool.connection() as conn, scope_of(actor):
                    await conn.execute(SLOW_INSERT, params)

    async def main() -> None:
        pool = AsyncConnectionPool(
            database.dsn,
            min_size=4,
            max_size=4,
            connection_class=AsyncAuditConnection,
            open=False,
        )
        async with pool:
            await asyncio.gather(*(work(pool, worker) for worker in range(THREADS)))

    asyncio.run(main())
    assert_attributed(run, THREADS * STATEMENTS)


def test_pipeline_transactions_from_threads(database: Database) -> None:
    """GHSA-8x7w-74gw-268h: 32 threads send pipelined transactions on a shared pool of 4. Each
    `execute` is tagged with its own caller's scope, a nested scope included, when it is
    queued."""
    run = str(uuid.uuid4())
    pool = ConnectionPool(
        database.dsn, min_size=4, max_size=4, connection_class=AuditConnection, open=False
    )

    def work(worker: int) -> None:
        actor = actor_of(worker)
        writer = actor and actor["id"]
        nested = {"type": "service", "id": f"job-{worker}"}
        rng = random.Random(worker)
        for _ in range(5):
            with pool.connection() as conn, conn.pipeline(), conn.transaction(), scope_of(actor):
                conn.execute(SLOW_INSERT, (run, writer, rng.uniform(0, 0.002)))
                with audit.scope(nested):
                    conn.execute(INSERT, (run, nested["id"]))
                conn.execute(INSERT, (run, writer))

    with pool:
        in_threads(32, work)
    assert_attributed(run, 32 * 5 * 3)


def test_psycopg2_batched_transactions_from_threads(database: Database) -> None:
    """GHSA-8x7w-74gw-268h with psycopg2: 32 threads send transactions of `execute_batch` and
    `execute_values` pages on a shared pool of 4. Each call is tagged with its own caller's
    scope, a nested scope included."""
    run = str(uuid.uuid4())

    def work(worker: int) -> None:
        actor = actor_of(worker)
        writer = actor and actor["id"]
        nested = f"job-{worker}"
        for _ in range(5):
            with pool.connection() as conn, scope_of(actor):
                cur = conn.cursor()
                extras.execute_batch(cur, INSERT, [(run, writer)] * 3, page_size=2)
                with audit.scope({"type": "service", "id": nested}):
                    values = "INSERT INTO note (run, writer) VALUES %s"
                    extras.execute_values(cur, values, [(run, nested)] * 3, page_size=2)
                cur.execute(SLOW_INSERT, (run, writer, 0.001))

    with drivers.Psycopg2Pool(database.dsn, 4) as pool:
        in_threads(32, work)
    assert_attributed(run, 32 * 5 * 7)


#: (holder, waiter) of the pool-of-1 handovers.
HANDOVERS = [
    (actor_of(1), actor_of(0)),  # scoped holder, unscoped waiter
    (actor_of(0), actor_of(2)),  # unscoped holder, scoped waiter
    (actor_of(3), actor_of(5)),  # two actors
]


def wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


@pytest.mark.parametrize("driver", DRIVERS)
def test_pool_of_one_hands_the_connection_to_a_waiter(database: Database, driver: str) -> None:
    """GHSA-48fr-5748-rm6m: the holder writes and releases to a waiter that queued meanwhile;
    each records its own scope, and the unscoped one records none."""
    run = str(uuid.uuid4())
    pool = drivers.pool(driver, database.dsn, 1)
    used: list[object] = []

    def handover(holder: dict[str, str] | None, waiter: dict[str, str] | None) -> None:
        held = threading.Event()

        def hold(_: int) -> None:
            with scope_of(holder), pool.connection() as conn:
                used.append(conn)
                held.set()
                wait_until(lambda: pool.get_stats().get("requests_waiting", 0) >= 1)
                drivers.run(conn, INSERT, (run, holder and holder["id"]))
                # DESIGN 3.4: read in the same transaction, which PgBouncer keeps on one server.
                assert db.rows(conn, PREPARED_TAGS) == [(0,)]

        def wait(_: int) -> None:
            assert held.wait(10)
            with scope_of(waiter), pool.connection() as conn:
                used.append(conn)
                drivers.run(conn, INSERT, (run, waiter and waiter["id"]))
                assert db.rows(conn, PREPARED_TAGS) == [(0,)]

        in_threads(2, lambda worker: (hold if worker == 0 else wait)(worker))

    with pool:
        for holder, waiter in HANDOVERS:
            handover(holder, waiter)
    assert len({id(conn) for conn in used}) == 1  # one connection, handed over each time
    assert_attributed(run, 2 * len(HANDOVERS))


async def assert_no_tag_prepared(conn: Any) -> None:
    cur = await conn.execute(PREPARED_TAGS)
    assert await cur.fetchone() == (0,)


def test_async_pool_of_one_hands_the_connection_to_a_waiting_task(database: Database) -> None:
    """GHSA-48fr-5748-rm6m with tasks: the waiting task runs in its own context."""
    run = str(uuid.uuid4())
    used: list[object] = []

    async def handover(
        pool: AsyncConnectionPool[Any],
        holder: dict[str, str] | None,
        waiter: dict[str, str] | None,
    ) -> None:
        held = asyncio.Event()

        async def hold() -> None:
            async with scope_of(holder), pool.connection() as conn:
                used.append(conn)
                held.set()
                while pool.get_stats().get("requests_waiting", 0) < 1:
                    await asyncio.sleep(0.005)
                await conn.execute(INSERT, (run, holder and holder["id"]))
                await assert_no_tag_prepared(conn)

        async def wait() -> None:
            await held.wait()
            async with scope_of(waiter), pool.connection() as conn:
                used.append(conn)
                await conn.execute(INSERT, (run, waiter and waiter["id"]))
                await assert_no_tag_prepared(conn)

        await asyncio.wait_for(asyncio.gather(hold(), wait()), 10)

    async def main() -> None:
        pool = AsyncConnectionPool(
            database.dsn,
            min_size=1,
            max_size=1,
            connection_class=AsyncAuditConnection,
            kwargs={"prepare_threshold": 0},
            open=False,
        )
        async with pool:
            for holder, waiter in HANDOVERS:
                await handover(pool, holder, waiter)

    asyncio.run(main())
    assert len({id(conn) for conn in used}) == 1
    assert_attributed(run, 2 * len(HANDOVERS))


def test_executemany_while_another_thread_uses_the_connection(database: Database) -> None:
    """A tagged `executemany` under `prepare_threshold=0` lifts preparation for the whole
    connection while it runs (DESIGN 3.2). Two such threads overlap, so the counted guard has
    more than one holder; a third thread on the same connection keeps its own actor, no tagged
    statement is prepared, and the threshold comes back when the last holder leaves."""
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn, prepare_threshold=0) as conn:

        def overlapping(rows: list[tuple[str, str]]) -> Iterator[tuple[str, str]]:
            """psycopg reads the rows inside the guard and the connection lock: wait until the
            other executemany thread holds the guard too, so it has two holders every run."""
            wait_until(lambda: _guards.get(conn, (0, None))[0] >= 2)
            yield from rows

        def work(worker: int) -> None:
            first = True
            if worker < 2:
                writer = ("alice", "carol")[worker]
                with audit.scope({"type": "user", "id": writer}):
                    for _ in range(20):
                        rows = [(run, writer)] * 5
                        conn.cursor().executemany(INSERT, overlapping(rows) if first else rows)
                        first = False
                return
            for statement in range(40):
                if statement % 2:
                    with audit.scope({"type": "user", "id": "bob"}):
                        conn.execute(INSERT, (run, "bob"))
                else:
                    conn.execute(INSERT, (run, None))

        in_threads(3, work)
        assert conn.prepare_threshold == 0
        for _ in range(2):
            conn.execute(INSERT, (run, None))  # prepared again, now that the guard is gone
        # Through PgBouncer, pg_prepared_statements is read in the same transaction.
        assert conn.execute(PREPARED_TAGS).fetchone() == (0,)
        untagged = conn.execute("SELECT count(*) FROM pg_prepared_statements").fetchone()
        assert untagged is not None
        assert untagged[0] > 0
        assert db.misattributed(conn, run, 200 + 40 + 2, full_actor) == []
        conn.rollback()
