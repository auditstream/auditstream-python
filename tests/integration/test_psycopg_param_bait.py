"""F-012: psycopg 3 merges bound values into the text client-side with `ClientCursor` and
`AsyncClientCursor`, after the query is tagged, and `COPY` rows travel as data. Whatever a value
holds, the scope's actor is recorded, the text ends with the scope's tag and holds exactly one
auditstream key, and the value is stored as it was (spec/transport.md, "Statements that already
carry a tag"). The psycopg2 twin is `test_parameters_never_override_the_scope` in
`test_psycopg2.py`; the template-string twin is in `test_templates_py314.py`."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import psycopg
import pytest
from psycopg import AsyncClientCursor, ClientCursor

from auditstream import audit
from auditstream.psycopg import AsyncAuditConnection, AuditConnection
from tests.support import db
from tests.support.db import Database
from tests.support.tags import ALICE, BAIT, TAG_ALICE, auditstream_keys, recorded_ids

INSERT = "INSERT INTO note (run, writer, body) VALUES (%s, %s, %s)"
STORED = "SELECT body FROM note WHERE run = %s ORDER BY id"
HERE = "WHERE xact_id = pg_current_xact_id() ORDER BY id"


def assert_scope_kept(sent: list[str], *, scs: bool = True) -> None:
    assert len(sent) == len(BAIT)
    for text in sent:
        assert text.endswith(TAG_ALICE), text
        assert auditstream_keys(text, standard_conforming_strings=scs) == 1, text


@pytest.mark.parametrize("scs", ["on", "off"])
@pytest.mark.parametrize("method", ["execute", "executemany"])
def test_client_cursor_values_never_override_the_scope(
    database: Database, method: str, scs: str
) -> None:
    run = str(uuid.uuid4())
    rows = [(run, "alice", value) for value in BAIT]
    with AuditConnection.connect(database.dsn, cursor_factory=ClientCursor) as conn:
        cur = conn.cursor()
        if scs == "off" and database.pg_major >= 19:  # PostgreSQL 19 refuses the setting
            with pytest.raises(psycopg.errors.FeatureNotSupported):
                cur.execute("SET LOCAL standard_conforming_strings = off")
            return
        cur.execute(f"SET LOCAL standard_conforming_strings = {scs}")
        with audit.scope(ALICE):
            if method == "execute":
                for row in rows:
                    cur.execute(INSERT, row)
            else:
                cur.executemany(INSERT, rows)
        assert_scope_kept(db.sent_queries(conn), scs=scs == "on")
        assert recorded_ids(db.changes(conn)) == ["alice"] * len(BAIT)
        assert db.rows(conn, STORED, (run,)) == [(value,) for value in BAIT]
        conn.rollback()


@pytest.mark.parametrize("method", ["execute", "executemany"])
def test_async_client_cursor_values_never_override_the_scope(
    database: Database, method: str
) -> None:
    run = str(uuid.uuid4())
    rows = [(run, "alice", value) for value in BAIT]

    async def main() -> tuple[list[str], list[Any], list[Any]]:
        conn = await AsyncAuditConnection.connect(database.dsn, cursor_factory=AsyncClientCursor)
        async with conn:
            cur = conn.cursor()
            async with audit.scope(ALICE):
                if method == "execute":
                    for row in rows:
                        await cur.execute(INSERT, row)
                else:
                    await cur.executemany(INSERT, rows)
            sent = await (await conn.execute(f"SELECT query FROM sent_query {HERE}")).fetchall()
            changes = await (
                await conn.execute(
                    f"SELECT actor, context, actor_source FROM auditstream.changes {HERE}"
                )
            ).fetchall()
            stored = await (await conn.execute(STORED, (run,))).fetchall()
            await conn.rollback()
            return [r[0] for r in sent], [tuple(c) for c in changes], [tuple(s) for s in stored]

    sent, changes, stored = asyncio.run(main())
    assert_scope_kept(sent)
    assert recorded_ids(changes) == ["alice"] * len(BAIT)
    assert stored == [(value,) for value in BAIT]


def test_copy_rows_never_override_the_scope(database: Database) -> None:
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn, cursor_factory=ClientCursor) as conn:
        copy = "COPY note (run, writer, body) FROM STDIN"
        with audit.scope(ALICE), conn.cursor().copy(copy) as writer:
            for value in BAIT:
                writer.write_row((run, "alice", value))
        [text] = db.sent_queries(conn)  # one COPY statement for every row
        assert text.endswith(TAG_ALICE)
        assert auditstream_keys(text) == 1
        assert recorded_ids(db.changes(conn)) == ["alice"] * len(BAIT)
        assert db.rows(conn, STORED, (run,)) == [(value,) for value in BAIT]
        conn.rollback()


def test_unscoped_value_at_the_end_is_not_an_actor(database: Database) -> None:
    """Outside a scope a value merged at the very end of the text is a literal, not a comment:
    the text ends with `')`, no actor is recorded."""
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn, cursor_factory=ClientCursor) as conn:
        cur = conn.cursor()
        for value in BAIT:
            cur.execute(INSERT, (run, None, value))
        assert all(text.endswith("')") for text in db.sent_queries(conn))
        assert recorded_ids(db.changes(conn)) == [None] * len(BAIT)
        conn.rollback()
