"""Proofs for audit findings F-008 and F-022: cursors that bypass the audited factory.

F-008: a cursor constructed directly on an audited connection (`psycopg.ClientCursor(conn)`,
`AsyncClientCursor(conn)`, `psycopg2.extensions.cursor(conn)`) does not go through
`conn.cursor()`, so it is not tagged. F-022: a `cursor_factory` set on a connection that
`instrument()` configured is not audited, and a pool keeps that factory for later borrowers.

DESIGN 8 (item 308-7) fixes both by documenting them, as spec/transport.md asks of an adapter
that does not tag some kind of call ("Adapters"). These tests pin the supported forms (tagged)
and the documented cases (not tagged), so the docs and the code cannot drift apart.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import psycopg
import psycopg2
import pytest
from psycopg import AsyncClientCursor, AsyncCursor, ClientCursor, Cursor, RawCursor
from psycopg2 import extensions
from psycopg_pool import ConnectionPool

import auditstream.psycopg2 as ap2
from auditstream import audit
from auditstream.psycopg import (
    AsyncAuditConnection,
    AuditConnection,
    audited_cursor_class,
    instrument,
)
from tests.support import db
from tests.support.db import Database

ALICE = {"type": "user", "id": "alice"}
INSERT = "INSERT INTO note (run, writer, body) VALUES (%s, %s, 'x')"
INSERT_RAW = "INSERT INTO note (run, writer, body) VALUES ($1, $2, 'x')"
TAGGED = ("alice", "comment")
UNTAGGED = (None, None)


def recorded(rows: list[tuple[Any, ...]]) -> list[tuple[str | None, str | None]]:
    return [(None if a is None else a["id"], s) for a, _, s in rows]


@pytest.mark.parametrize("cursor_class", [ClientCursor, Cursor, RawCursor])
@pytest.mark.parametrize("wiring", ["AuditConnection", "instrument"])
def test_f008_psycopg_cursor_forms(database: Database, cursor_class: Any, wiring: str) -> None:
    run = str(uuid.uuid4())
    if wiring == "AuditConnection":
        conn: psycopg.Connection[Any] = AuditConnection.connect(database.dsn)
    else:
        conn = instrument(psycopg.connect(database.dsn))
    query = INSERT_RAW if cursor_class is RawCursor else INSERT
    with conn:
        with audit.scope(ALICE):
            conn.cursor().execute(INSERT, (run, "alice"))
            audited_cursor_class(cursor_class)(conn).execute(query, (run, "alice"))
            cursor_class(conn).execute(query, (run, "alice"))  # documented: not tagged
        assert recorded(db.changes(conn)) == [TAGGED, TAGGED, UNTAGGED]
        conn.rollback()


@pytest.mark.parametrize("cursor_class", [AsyncClientCursor, AsyncCursor])
def test_f008_async_psycopg_cursor_forms(database: Database, cursor_class: Any) -> None:
    run = str(uuid.uuid4())

    async def main() -> list[tuple[Any, ...]]:
        async with await AsyncAuditConnection.connect(database.dsn) as conn:
            async with audit.scope(ALICE):
                await conn.cursor().execute(INSERT, (run, "alice"))
                await audited_cursor_class(cursor_class)(conn).execute(INSERT, (run, "alice"))
                await cursor_class(conn).execute(INSERT, (run, "alice"))  # documented
            cur = conn.cursor()
            await cur.execute(
                "SELECT actor, context, actor_source FROM auditstream.changes"
                " WHERE xact_id = pg_current_xact_id() ORDER BY id"
            )
            rows = [tuple(r) for r in await cur.fetchall()]
            await conn.rollback()
            return rows

    assert recorded(asyncio.run(main())) == [TAGGED, TAGGED, UNTAGGED]


@pytest.mark.parametrize("wiring", ["connect", "AuditConnection", "instrument"])
def test_f008_psycopg2_cursor_forms(database: Database, wiring: str) -> None:
    run = str(uuid.uuid4())
    if wiring == "connect":
        conn = ap2.connect(database.dsn)
    elif wiring == "AuditConnection":
        conn = psycopg2.connect(database.dsn, connection_factory=ap2.AuditConnection)
    else:
        conn = ap2.instrument(psycopg2.connect(database.dsn))
    try:
        with audit.scope(ALICE):
            conn.cursor().execute(INSERT, (run, "alice"))
            ap2.audited_cursor_class(extensions.cursor)(conn).execute(INSERT, (run, "alice"))
            extensions.cursor(conn).execute(INSERT, (run, "alice"))  # documented: not tagged
        assert recorded(db.changes(conn)) == [TAGGED, TAGGED, UNTAGGED]
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.parametrize("setup", ["connection_class=AuditConnection", "configure=instrument"])
def test_f022_a_borrower_setting_cursor_factory(database: Database, setup: str) -> None:
    """One borrower sets `conn.cursor_factory = ClientCursor` and gives the connection back; the
    next borrower writes inside alice's scope. `connection_class=AuditConnection` (what the README
    recommends) wraps the factory and records alice; with `configure=instrument` the pool keeps
    the unaudited factory and the actor is lost, as the README and `instrument()` say."""
    run = str(uuid.uuid4())
    wiring: dict[str, Any] = (
        {"connection_class": AuditConnection}
        if setup == "connection_class=AuditConnection"
        else {"configure": instrument}
    )
    with ConnectionPool(
        database.dsn, min_size=1, max_size=1, kwargs={"autocommit": True}, **wiring
    ) as pool:
        with pool.connection() as conn:
            conn.cursor_factory = ClientCursor
            conn.execute(INSERT, (run, None))
        with pool.connection() as conn, audit.scope(ALICE):
            conn.execute(INSERT, (run, "alice"))
    with db.connect() as check:
        problems = db.misattributed(check, run, 2, lambda writer: {"type": "user", "id": writer})
    if setup == "connection_class=AuditConnection":
        assert problems == []
    else:
        assert problems == ["writer 'alice' recorded as None (None)"]
