"""The psycopg 3 integration (DESIGN 3.2) against PostgreSQL: every call kind is tagged with the
scope read when it is called, and no tagged statement is ever prepared on the server."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import psycopg
import pytest
from psycopg import AsyncConnection, ClientCursor, RawCursor, sql
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from auditstream import Scope, audit
from auditstream.psycopg import (
    AsyncAuditConnection,
    AuditConnection,
    AuditCursorMixin,
    instrument,
)
from auditstream.transport import decode_sql, tag_sql
from tests.support import db
from tests.support.db import Database
from tests.support.drivers import PREPARED_TAGS
from tests.support.tags import auditstream_keys

ALICE = {"type": "user", "id": "alice"}
BOB = {"type": "user", "id": "bob"}
INSERT = "INSERT INTO note (run, writer, body) VALUES (%s, %s, 'x')"


def tagged_for(text: str, actor_id: str) -> bool:
    decoded = decode_sql(text)
    return (
        auditstream_keys(text) == 1
        and text.endswith("*/")
        and decoded.actor is not None
        and decoded.actor["id"] == actor_id
    )


def recorded(conn: psycopg.Connection[Any]) -> list[str | None]:
    """The actor ID recorded for each change of the transaction (`comment` source)."""
    return [
        None if a is None else (a["id"] if s == "comment" else s) for a, _, s in db.changes(conn)
    ]


@pytest.mark.parametrize("kind", ["str", "bytes", "composed"])
def test_execute_tags_every_query_kind(database: Database, kind: str) -> None:
    run = str(uuid.uuid4())
    query: Any = {
        "str": INSERT,
        "bytes": INSERT.encode(),
        "composed": sql.SQL("INSERT INTO {} (run, writer, body) VALUES (%s, %s, 'x')").format(
            sql.Identifier("note")
        ),
    }[kind]
    with AuditConnection.connect(database.dsn) as conn:
        with audit.scope(ALICE):
            conn.execute(query, (run, "alice"))
        conn.execute(query, (run, None))
        sent = db.sent_queries(conn)
        assert tagged_for(sent[0], "alice")
        assert auditstream_keys(sent[1]) == 0
        assert recorded(conn) == ["alice", None]
        conn.rollback()


def test_tagged_statements_are_never_prepared(database: Database) -> None:
    """Rule 5 of CLAUDE.md, against `prepare_threshold=0` and `prepare=True`."""
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn, prepare_threshold=0) as conn:
        with audit.scope(ALICE):
            for _ in range(5):
                conn.execute(INSERT, (run, "alice"), prepare=True)
            conn.cursor().executemany(INSERT, [(run, "alice")] * 5)
        assert conn.prepare_threshold == 0  # the guard gave it back
        # Outside a scope, an existing tag is kept and still not prepared.
        tagged = tag_sql(INSERT, Scope.build(BOB))
        for _ in range(3):
            conn.execute(tagged, (run, "bob"))  # type: ignore[call-overload]
        conn.execute("SELECT count(*) FROM note WHERE run = %s", (run,))
        assert conn.execute(PREPARED_TAGS).fetchone() == (0,)
        untagged = conn.execute("SELECT count(*) FROM pg_prepared_statements").fetchone()
        assert untagged is not None
        assert untagged[0] > 0
        assert recorded(conn) == ["alice"] * 10 + ["bob"] * 3
        conn.rollback()


def test_executemany_with_returning_and_pipeline(database: Database) -> None:
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn) as conn:
        cur = conn.cursor()
        with audit.scope(ALICE):
            cur.executemany(INSERT + " RETURNING writer", [(run, "alice")] * 3, returning=True)
            writers = [row for _ in cur.results() for row in cur.fetchall()]
            with conn.pipeline():
                conn.execute(INSERT, (run, "alice"))
                with audit.scope(BOB):
                    conn.execute(INSERT, (run, "bob"))
        assert writers == [("alice",)] * 3
        assert recorded(conn) == ["alice"] * 4 + ["bob"]
        conn.rollback()


def test_stream_reads_the_scope_when_called(database: Database) -> None:
    with AuditConnection.connect(database.dsn) as conn:
        with audit.scope(ALICE):
            rows = conn.cursor().stream("SELECT current_query()")
        with audit.scope(BOB):
            [(text,)] = list(rows)
        assert tagged_for(text, "alice")


def test_copy_is_tagged(database: Database) -> None:
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn) as conn:
        with audit.scope(ALICE):
            copy = conn.cursor().copy("COPY note (run, writer, body) FROM STDIN")
        with copy as writer:
            writer.write_row((run, "alice", "x"))
            writer.write_row((run, "alice", "y"))
        assert tagged_for(db.sent_queries(conn)[0], "alice")
        assert recorded(conn) == ["alice", "alice"]
        conn.rollback()


@pytest.mark.parametrize("factory", [ClientCursor, RawCursor])
def test_cursor_factories_set_later_stay_audited(database: Database, factory: type[Any]) -> None:
    run = str(uuid.uuid4())
    query = INSERT if factory is ClientCursor else INSERT.replace("%s", "$1", 1).replace("%s", "$2")
    with AuditConnection.connect(database.dsn) as conn:
        conn.cursor_factory = factory
        cur = conn.cursor()
        assert isinstance(cur, factory)
        assert isinstance(cur, AuditCursorMixin)
        with audit.scope(ALICE):
            cur.execute(query, (run, "alice"))
        assert recorded(conn) == ["alice"]
        conn.rollback()


def test_instrument_an_existing_connection_and_a_pool(database: Database) -> None:
    run = str(uuid.uuid4())
    with psycopg.connect(database.dsn, cursor_factory=ClientCursor) as conn:
        assert instrument(instrument(conn)) is conn
        mro = conn.cursor_factory.__mro__
        assert mro[1] is ClientCursor
        assert mro[mro.index(AuditCursorMixin) + 1] is psycopg.Cursor
        assert not isinstance(conn.cursor(name="server"), AuditCursorMixin)  # documented
        conn.rollback()
    for pool in (
        ConnectionPool(database.dsn, min_size=1, max_size=1, configure=instrument, open=False),
        ConnectionPool(
            database.dsn, min_size=1, max_size=1, connection_class=AuditConnection, open=False
        ),
    ):
        with pool, pool.connection() as conn:
            with audit.scope(ALICE):
                conn.execute(INSERT, (run, "alice"))
            assert recorded(conn) == ["alice"]
            conn.rollback()


async def async_recorded(conn: AsyncConnection[Any]) -> list[str | None]:
    cur = await conn.execute(
        "SELECT actor->>'id' FROM auditstream.changes"
        " WHERE xact_id = pg_current_xact_id() ORDER BY id"
    )
    return [row[0] for row in await cur.fetchall()]


def test_async_cursors_tag_every_call_kind(database: Database) -> None:
    run = str(uuid.uuid4())

    async def main() -> None:
        pool = AsyncConnectionPool(
            database.dsn, min_size=1, max_size=1, connection_class=AsyncAuditConnection, open=False
        )
        async with pool, pool.connection() as conn:
            cur = conn.cursor()
            async with audit.scope(ALICE):
                await conn.execute(INSERT, (run, "alice"), prepare=True)
                await cur.executemany(INSERT, [(run, "alice")] * 2)
                rows = cur.stream("SELECT current_query()")
                copy = cur.copy("COPY note (run, writer, body) FROM STDIN")
            async with copy as writer:
                await writer.write_row((run, "alice", "x"))
            [(text,)] = [row async for row in rows]
            assert tagged_for(text, "alice")
            assert await async_recorded(conn) == ["alice"] * 4
            await conn.rollback()

    asyncio.run(main())


PIPELINE_ROUNDS = 3


@pytest.mark.parametrize("returning", [False, True], ids=["plain", "returning"])
def test_executemany_in_an_explicit_pipeline_at_threshold_0_is_never_prepared(
    database: Database, returning: bool
) -> None:
    """F-033: the executemany guard is released when the call returns, but in an explicit
    pipeline psycopg processes the results (and its prepare bookkeeping) only at the next sync.
    At `prepare_threshold=0`, no tagged statement may end up prepared, the threshold comes back,
    and every row carries the actor of the scope it was sent in."""
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn, prepare_threshold=0) as conn:
        cur = conn.cursor()
        expected: list[str | None] = []
        for _ in range(PIPELINE_ROUNDS):
            with conn.pipeline():
                with audit.scope(ALICE):
                    cur.executemany(
                        INSERT + " RETURNING writer", [(run, "alice")] * 3, returning=returning
                    )
                    with audit.scope(BOB):
                        conn.execute(INSERT, (run, "bob"), prepare=True)
                cur.executemany(INSERT, [(run, None)] * 2)  # untagged, outside a scope
            # Queued in a scope, results read only at the pipeline's sync, outside it.
            with conn.pipeline():
                with audit.scope(BOB):
                    cur.executemany(INSERT, [(run, "bob")] * 2)
                conn.execute("SELECT 1")
            expected += ["alice"] * 3 + ["bob"] + [None] * 2 + ["bob"] * 2
            assert conn.prepare_threshold == 0
            assert conn.execute(PREPARED_TAGS).fetchone() == (0,)
        assert recorded(conn) == expected
        conn.rollback()


def test_async_executemany_in_an_explicit_pipeline_at_threshold_0_is_never_prepared(
    database: Database,
) -> None:
    """F-033, async: the same as the sync pipeline test, on an `AsyncAuditConnection`."""
    run = str(uuid.uuid4())

    async def main() -> None:
        conn = await AsyncAuditConnection.connect(database.dsn, prepare_threshold=0)
        async with conn:
            cur = conn.cursor()
            expected: list[str | None] = []
            for _ in range(PIPELINE_ROUNDS):
                for returning in (False, True):
                    async with conn.pipeline():
                        async with audit.scope(ALICE):
                            await cur.executemany(
                                INSERT + " RETURNING writer",
                                [(run, "alice")] * 3,
                                returning=returning,
                            )
                            async with audit.scope(BOB):
                                await conn.execute(INSERT, (run, "bob"), prepare=True)
                        await cur.executemany(INSERT, [(run, None)] * 2)
                    expected += ["alice"] * 3 + ["bob"] + [None] * 2
                    assert conn.prepare_threshold == 0
                    found = await (await conn.execute(PREPARED_TAGS)).fetchone()
                    assert found == (0,)
            assert await async_recorded(conn) == expected
            await conn.rollback()

    asyncio.run(main())
