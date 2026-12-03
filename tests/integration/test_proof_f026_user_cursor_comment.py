"""Proof for audit finding F-026: a user's cursor subclass that appends its own comment (what
sqlcommenter-style tracing integrations do) must not cost the statement its actor.

DESIGN 3.2 and 3.3 support a user's cursor subclass. `audited_cursor_class` used to build
`(AuditCursorMixin, base)` / `(AuditCursor, base)`, so the audit mixin tagged first and the user's
`execute` appended its comment after the tag, which then was no longer the final comment
(spec/transport.md, "Wire format"): the actor was recorded NULL. It now builds `(base, mixin)`.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import psycopg
import psycopg2.extensions

import auditstream.psycopg2 as ap2
from auditstream import audit
from auditstream.psycopg import AsyncAuditConnection, AuditConnection
from tests.support import db
from tests.support.db import Database

ALICE = {"type": "user", "id": "alice"}
INSERT = "INSERT INTO note (run, writer, body) VALUES (%s, 'alice', 'x')"
TRACE = " /*traceparent='00-abc-def-01'*/"


class TracingCursor(psycopg.Cursor[Any]):
    def execute(self, query: Any, params: Any = None, **kwargs: Any) -> Any:  # type: ignore[override]
        return super().execute(query + TRACE, params, **kwargs)


class AsyncTracingCursor(psycopg.AsyncCursor[Any]):
    async def execute(self, query: Any, params: Any = None, **kwargs: Any) -> Any:  # type: ignore[override]
        return await super().execute(query + TRACE, params, **kwargs)


class TracingCursor2(psycopg2.extensions.cursor):
    def execute(self, query: Any, vars: Any = None) -> Any:
        # The query may come as str or bytes.
        trace = TRACE.encode() if isinstance(query, bytes) else TRACE
        return super().execute(query + trace, vars)


def test_f026_psycopg_user_cursor_subclass_appending_a_comment_keeps_the_actor(
    database: Database,
) -> None:
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn) as conn:
        conn.cursor_factory = TracingCursor  # wrapped by the audited setter (DESIGN 3.2)
        with audit.scope(ALICE):
            conn.cursor().execute(INSERT, (run,))
        sent = db.sent_queries(conn)
        actors = [a for a, _, _ in db.changes(conn)]
        conn.rollback()
    assert actors == [ALICE], f"sent {sent!r}"


def test_f026_async_psycopg_user_cursor_subclass_appending_a_comment_keeps_the_actor(
    database: Database,
) -> None:
    run = str(uuid.uuid4())

    async def main() -> tuple[list[Any], list[Any]]:
        async with await AsyncAuditConnection.connect(database.dsn) as conn:
            conn.cursor_factory = AsyncTracingCursor  # wrapped by the audited setter
            with audit.scope(ALICE):
                await conn.cursor().execute(INSERT, (run,))
            check = conn.cursor()
            await check.execute(
                "SELECT query FROM sent_query WHERE xact_id = pg_current_xact_id() ORDER BY id"
            )
            sent = [r[0] for r in await check.fetchall()]
            await check.execute(
                "SELECT actor FROM auditstream.changes"
                " WHERE xact_id = pg_current_xact_id() ORDER BY id"
            )
            actors = [r[0] for r in await check.fetchall()]
            await conn.rollback()
        return sent, actors

    sent, actors = asyncio.run(main())
    assert actors == [ALICE], f"sent {sent!r}"


def test_f026_psycopg2_user_cursor_subclass_appending_a_comment_keeps_the_actor(
    database: Database,
) -> None:
    run = str(uuid.uuid4())
    conn = ap2.connect(database.dsn, cursor_factory=TracingCursor2)
    try:
        with audit.scope(ALICE):
            conn.cursor().execute(INSERT, (run,))
        sent = db.sent_queries(conn)
        actors = [a for a, _, _ in db.changes(conn)]
        conn.rollback()
    finally:
        conn.close()
    assert actors == [ALICE], f"sent {sent!r}"
