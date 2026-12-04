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
import gc
import os
import random
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg
import pytest
from psycopg import AsyncConnection
from psycopg2 import extras
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from auditstream import audit
from auditstream.psycopg import AsyncAuditConnection, AuditConnection, _guards
from tests.support import db, drivers
from tests.support.db import Database
from tests.support.drivers import DRIVERS, PREPARED_TAGS
from tests.support.load import actor_of, assert_attributed, full_actor, in_threads, scope_of

INSERT = "INSERT INTO note (run, writer, body) VALUES (%s, %s, 'x')"
SLOW_INSERT = "INSERT INTO note (run, writer, body) SELECT %s, %s, 'x' FROM pg_sleep(%s)"
THREADS = 64
STATEMENTS = 25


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


def test_async_pipeline_transactions_from_tasks(database: Database) -> None:
    """GHSA-8x7w-74gw-268h with tasks (F-049): 32 tasks send pipelined transactions on a shared
    async pool of 4. `AsyncAuditCursorMixin.execute` tags each statement with its own caller's
    scope, a nested scope included, when it is queued: statements of one pipeline are never
    batched under the scope of the first."""
    run = str(uuid.uuid4())

    async def work(pool: AsyncConnectionPool[Any], worker: int) -> None:
        actor = actor_of(worker)
        writer = actor and actor["id"]
        nested = {"type": "service", "id": f"job-{worker}"}
        rng = random.Random(worker)
        for _ in range(5):
            async with (
                pool.connection() as conn,
                conn.pipeline(),
                conn.transaction(),
                scope_of(actor),
            ):
                await conn.execute(SLOW_INSERT, (run, writer, rng.uniform(0, 0.002)))
                async with audit.scope(nested):
                    await conn.execute(INSERT, (run, nested["id"]))
                await conn.execute(INSERT, (run, writer))

    async def main() -> None:
        pool = AsyncConnectionPool(
            database.dsn,
            min_size=4,
            max_size=4,
            connection_class=AsyncAuditConnection,
            open=False,
        )
        async with pool:
            await asyncio.gather(*(work(pool, worker) for worker in range(32)))

    asyncio.run(main())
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


# Work that inherits a scope it did not open (item 308-9). Each case writes the actor the docs
# say it gets: docs/sqlalchemy.md "Threads and pools", docs/flask.md and `audit.bind`.

INHERIT = bool(getattr(sys.flags, "thread_inherit_context", 0))

EXECUTOR_CHILD = r"""
import asyncio, sys
from concurrent.futures import ThreadPoolExecutor
from psycopg_pool import ConnectionPool
from auditstream import audit
from auditstream.psycopg import AuditConnection

dsn, run = sys.argv[1], sys.argv[2]
inherit = bool(getattr(sys.flags, "thread_inherit_context", 0))
INSERT = "INSERT INTO note (run, writer, body) VALUES (%s, %s, 'x')"
pool = ConnectionPool(dsn, min_size=1, max_size=2, connection_class=AuditConnection, open=True)

def write(writer):
    with pool.connection() as conn:
        conn.execute(INSERT, (run, writer))

def user(name):
    return {"type": "user", "id": name}

creator = "alice" if inherit else None  # the scope the worker thread started in, if inherited
executor = ThreadPoolExecutor(max_workers=1)  # module-level, shared by every request
with audit.scope(user("alice")):  # alice's request is the first to use it
    executor.submit(audit.bind(write), "alice").result()
executor.submit(write, creator).result()  # a request with no scope, unbound
executor.submit(audit.bind(write), None).result()  # bound outside any scope: no actor
with audit.scope(user("bob")):
    executor.submit(write, creator).result()  # unbound
    executor.submit(audit.bind(write), "bob").result()
executor.shutdown()

async def main():
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    first = "carol" if inherit else None
    async with audit.scope(user("carol")):
        await loop.run_in_executor(None, write, first)  # starts the worker, in carol's scope
    async with audit.scope(user("dave")):
        await loop.run_in_executor(None, write, first)
        await loop.run_in_executor(None, audit.bind(write), "dave")
        await asyncio.to_thread(write, "dave")  # to_thread copies the caller's context
    await loop.run_in_executor(None, write, first)
    await loop.run_in_executor(None, audit.bind(write), None)

asyncio.run(main())
pool.close()
print(int(inherit))
"""


@pytest.mark.parametrize("inherit", ["0", "1"])
def test_f016_unbound_executor_work_runs_in_the_context_its_worker_thread_started_in(
    database: Database, inherit: str
) -> None:
    """Audit proof F-016: with Python 3.14 `thread_inherit_context` (the default of free-threaded
    builds), a worker thread keeps a copy of the context it started in, so unbound executor work
    records the actor of the request that started the worker. `audit.bind` gives every job its
    caller's actor, or none when it is called outside any scope. The child interpreter runs with
    the option on or off; before 3.14 it does not exist and the child inherits nothing."""
    run = str(uuid.uuid4())
    option = f"thread_inherit_context={inherit}"
    child = subprocess.run(
        [sys.executable, "-X", option, "-c", EXECUTOR_CHILD, database.dsn, run],
        env={**os.environ, "PYTHON_THREAD_INHERIT_CONTEXT": inherit},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == (inherit if sys.version_info >= (3, 14) else "0")
    with db.connect() as conn:
        assert db.misattributed(conn, run, 11, full_actor) == []


@pytest.mark.parametrize("closed", ["by the cycle collector", "by its last reference", "inside"])
def test_f018_generator_cleanup_runs_under_the_scope_where_it_is_closed(
    database: Database, closed: str
) -> None:
    """Audit proof F-018: alice's request advances a generator whose `finally` writes, and
    drops it. Its cleanup runs where the generator is closed or collected: here inside bob's
    scope, so it records bob. Closed inside alice's scope (`contextlib.closing`), it records
    alice."""
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn, autocommit=True) as conn:

        def lazy_export(writer: str) -> Iterator[None]:
            try:
                yield
            finally:
                conn.execute(INSERT, (run, writer))  # e.g. release a lock row

        gc.disable()
        try:
            with audit.scope(full_actor("alice")):
                if closed == "inside":
                    with contextlib.closing(lazy_export("alice")) as export:
                        next(export)
                else:
                    export = lazy_export("bob")
                    next(export)
                    if closed == "by the cycle collector":
                        holder: list[Any] = [export]
                        holder.append(holder)  # a reference cycle, as a stopped request leaves
                        del holder, export
            with audit.scope(full_actor("bob")):
                if closed == "by the cycle collector":
                    gc.collect()  # any allocation in bob's request can trigger it
                elif closed == "by its last reference":
                    del export
        finally:
            gc.enable()
    with db.connect() as check:
        assert db.misattributed(check, run, 1, full_actor) == []


@pytest.mark.parametrize("closed", ["by the event loop", "inside"])
def test_f018_async_generator_cleanup_runs_under_the_scope_where_it_is_closed(
    database: Database, closed: str
) -> None:
    """Audit proof F-018, asyncio: the event loop's hook finalizes an abandoned async generator
    in the context current when it is collected, here bob's task. Closed inside alice's scope
    (`contextlib.aclosing`), its cleanup records alice."""
    run = str(uuid.uuid4())

    async def main() -> None:
        conn = await AsyncAuditConnection.connect(database.dsn, autocommit=True)
        async with conn:

            async def lazy_export(writer: str) -> AsyncIterator[None]:
                try:
                    yield
                finally:
                    await conn.execute(INSERT, (run, writer))

            async def alice() -> None:
                async with audit.scope(full_actor("alice")):
                    if closed == "inside":
                        async with contextlib.aclosing(lazy_export("alice")) as export:
                            await anext(export)
                    else:
                        export = lazy_export("bob")
                        await anext(export)
                        holder: list[Any] = [export]
                        holder.append(holder)

            async def bob() -> None:
                async with audit.scope(full_actor("bob")):
                    gc.collect()
                    for _ in range(10):
                        await asyncio.sleep(0.01)

            gc.disable()
            try:
                await asyncio.create_task(alice())
                await asyncio.create_task(bob())
            finally:
                gc.enable()

    asyncio.run(main())
    with db.connect() as check:
        assert db.misattributed(check, run, 1, full_actor) == []


@pytest.mark.parametrize("opened", ["inside a scope", "at startup"])
def test_f020_async_pool_runs_configure_under_the_scope_it_was_opened_in(
    database: Database, opened: str
) -> None:
    """Audit proof F-020: `AsyncConnectionPool.open()` starts its worker tasks in the current
    context, and every connection opened later runs `configure` there: under alice's scope when
    her request opened the pool, even while bob's request makes it grow. Opened at startup,
    outside any scope, `configure` runs with no actor."""
    run = str(uuid.uuid4())
    writer = "alice" if opened == "inside a scope" else None

    async def configure(conn: AsyncConnection[Any]) -> None:
        await conn.execute(INSERT, (run, writer))
        await conn.commit()

    async def main() -> None:
        pool = AsyncConnectionPool(
            database.dsn,
            min_size=1,
            max_size=2,
            connection_class=AsyncAuditConnection,
            configure=configure,
            open=False,
        )
        async with scope_of(full_actor("alice") if writer else None):
            await pool.open(wait=True)
        try:
            async with audit.scope(full_actor("bob")), pool.connection(), pool.connection():
                pass  # bob's request makes the pool grow
        finally:
            await pool.close()

    asyncio.run(main())
    with db.connect() as check:
        assert db.misattributed(check, run, 2, full_actor) == []


@pytest.mark.parametrize("opened", ["inside a scope", "at startup"])
def test_f020_sync_pool_runs_configure_under_the_context_of_its_threads(
    database: Database, opened: str
) -> None:
    """Audit proof F-020: `ConnectionPool` runs `configure` in its worker threads, which start
    with no scope by default, and in the context of the code that opened the pool with
    `thread_inherit_context`. Opened at startup, outside any scope, it runs with no actor either
    way."""
    run = str(uuid.uuid4())
    writer = "alice" if opened == "inside a scope" and INHERIT else None

    def configure(conn: psycopg.Connection[Any]) -> None:
        conn.execute(INSERT, (run, writer))
        conn.commit()

    pool = ConnectionPool(
        database.dsn,
        min_size=1,
        max_size=2,
        connection_class=AuditConnection,
        configure=configure,
        open=False,
    )
    with scope_of(full_actor("alice") if opened == "inside a scope" else None):
        pool.open(wait=True)
    try:
        with audit.scope(full_actor("bob")), pool.connection(), pool.connection():
            pass  # bob's request makes the pool grow
    finally:
        pool.close()
    with db.connect() as check:
        assert db.misattributed(check, run, 2, full_actor) == []


def test_failed_reverse_order_exit_leaves_no_scope_in_a_reused_thread(database: Database) -> None:
    """Audit proof F-017: a bound job keeps a generator that holds a scope across a `yield` (the
    documented misuse), so its wrapper raises `scopes must exit in reverse order`. A later
    unbound job of the same worker thread must still record no actor."""
    run = str(uuid.uuid4())
    kept: list[Iterator[None]] = []

    def paginator() -> Iterator[None]:
        with audit.scope(full_actor("alice")):
            yield

    def job() -> None:
        page = paginator()
        next(page)
        kept.append(page)

    def unbound_write() -> None:
        with AuditConnection.connect(database.dsn, autocommit=True) as conn:
            conn.execute(INSERT, (run, None))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with pytest.raises(RuntimeError, match="reverse order"):
            executor.submit(audit.bind(job)).result()
        executor.submit(unbound_write).result()
        with db.connect() as conn:
            assert db.misattributed(conn, run, 1, full_actor) == []
        with pytest.raises(RuntimeError, match="reverse order"):  # its exit is out of order too
            executor.submit(kept.pop().close).result()
        executor.submit(unbound_write).result()
    with db.connect() as conn:
        assert db.misattributed(conn, run, 2, full_actor) == []


def test_a_late_misordered_exit_leaves_another_jobs_live_scope_alone(database: Database) -> None:
    """F-017 review: a failed job bound under bob keeps a generator holding alice's scope.
    Closing it later inside carol's job must not bring bob back: carol's writes are carol's."""
    run = str(uuid.uuid4())
    kept: list[Iterator[None]] = []

    def paginator() -> Iterator[None]:
        with audit.scope(full_actor("alice")):
            yield

    def buggy() -> None:
        page = paginator()
        next(page)
        kept.append(page)

    def carol_job() -> None:
        with AuditConnection.connect(database.dsn, autocommit=True) as conn:
            conn.execute(INSERT, (run, "carol"))
            with pytest.raises(RuntimeError, match="reverse order"):
                kept.pop().close()  # as a finalizer would, when carol drops the cached page
            conn.execute(INSERT, (run, "carol"))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with audit.scope(full_actor("bob")):
            for_bob = audit.bind(buggy)
        with pytest.raises(RuntimeError, match="reverse order"):
            executor.submit(for_bob).result()
        with audit.scope(full_actor("carol")):
            for_carol = audit.bind(carol_job)
        executor.submit(for_carol).result()
    with db.connect() as conn:
        assert db.misattributed(conn, run, 2, full_actor) == []


def test_a_generator_leaked_unbound_closed_inside_another_jobs_with_leaves_it_alone(
    database: Database,
) -> None:
    """F-017 review round 3: unbound jobs leak generators holding bob's, then alice's scope (the
    documented misuse). Closing alice's inside a later job's own `with audit.scope(carol)` must
    not bring bob back: rule 4 raises and resets nothing, and carol's writes are carol's."""
    run = str(uuid.uuid4())
    kept: list[Iterator[None]] = []

    def leak(actor: str) -> None:
        def paginator() -> Iterator[None]:
            with audit.scope(full_actor(actor)):
                yield

        page = paginator()
        next(page)
        kept.append(page)

    def carol_job() -> None:
        with (
            audit.scope(full_actor("carol")),
            AuditConnection.connect(database.dsn, autocommit=True) as conn,
        ):
            conn.execute(INSERT, (run, "carol"))
            with pytest.raises(RuntimeError, match="reverse order"):
                kept.pop().close()  # as a finalizer would, when carol drops the cached page
            conn.execute(INSERT, (run, "carol"))

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(leak, "bob").result()
        executor.submit(leak, "alice").result()
        executor.submit(carol_job).result()
        with pytest.raises(RuntimeError, match="reverse order"):
            executor.submit(kept.pop().close).result()
    with db.connect() as conn:
        assert db.misattributed(conn, run, 2, full_actor) == []
