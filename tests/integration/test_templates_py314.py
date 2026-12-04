"""Template strings through PostgreSQL, sync and async (DESIGN 3.2 and 7): the text the server
received carries exactly one tag, at its end, and the scope's actor is recorded. Outside a scope
the text is what psycopg sends without Auditstream.

Collected on Python 3.14 and newer only (tests/conftest.py)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from string.templatelib import Template
from typing import Any

import pytest
from psycopg import AsyncClientCursor, AsyncCursor, ClientCursor, Cursor, sql

from auditstream import Scope, audit
from auditstream.psycopg import AsyncAuditConnection, AuditConnection
from auditstream.transport import decode_sql, retag_sql
from tests.support import db
from tests.support.db import Database
from tests.support.tags import BAIT, TAG_ALICE, auditstream_keys, recorded_ids

ALICE = {"type": "user", "id": "alice"}
BOB = {"type": "user", "id": "bob"}
BOB_TAG = retag_sql("", Scope.build(BOB))


def plain(run: str) -> Template:
    return t"INSERT INTO note (run, writer, body) VALUES ({run}, 'alice', 'x')"


def identifier(run: str) -> Template:
    table, column = "note", "body"
    return t"INSERT INTO {table:i} (run, writer, {column:i}) VALUES ({run}, 'alice', 'x')"


def literal(run: str) -> Template:
    body = "it's"
    return t"INSERT INTO note (run, writer, body) VALUES ({run:l}, 'alice', {body:l})"


def nested(run: str) -> Template:
    values = t"VALUES ({run}, 'alice', {'x'})"
    return t"INSERT INTO note (run, writer, body) {values:q}"


def existing_tag(run: str) -> Template:
    tag = sql.SQL(BOB_TAG)  # type: ignore[arg-type]
    return t"INSERT INTO note (run, writer, body) VALUES ({run}, 'alice', 'x') {tag:q}"


CASES: dict[str, Callable[[str], Template]] = {
    f.__name__: f for f in (plain, identifier, literal, nested, existing_tag)
}
CURSORS = {"server-params": (Cursor, AsyncCursor), "client": (ClientCursor, AsyncClientCursor)}


def check(case: str, sent: list[str], recorded: list[Any], unscoped_reference: str) -> None:
    scoped, unscoped = sent
    assert auditstream_keys(scoped) == 1
    assert scoped.endswith("*/")
    assert decode_sql(scoped).actor == ALICE
    # Outside a scope an existing tag is kept.
    assert recorded == [ALICE, BOB if case == "existing_tag" else None]
    assert unscoped == unscoped_reference


def reference_text(database: Database, query: Template, factory: type[Any]) -> str:
    """What psycopg sends for `query` without Auditstream."""
    with db.connect(database.dsn, cursor_factory=factory) as conn:
        conn.cursor().execute(query)
        [text] = db.sent_queries(conn)
        conn.rollback()
        return text


@pytest.mark.parametrize("cursor", list(CURSORS))
@pytest.mark.parametrize("case", list(CASES))
@pytest.mark.parametrize("prepare_threshold", [5, 0])
def test_sync(database: Database, case: str, cursor: str, prepare_threshold: int) -> None:
    run = str(uuid.uuid4())
    query = CASES[case](run)
    factory = CURSORS[cursor][0]
    with AuditConnection.connect(
        database.dsn, cursor_factory=factory, prepare_threshold=prepare_threshold
    ) as conn:
        for _ in range(3):  # enough to reach any preparation threshold
            with audit.scope(ALICE):
                conn.execute(query)
        conn.execute(CASES[case](run))
        sent = db.sent_queries(conn)
        changes = db.changes(conn)
        assert sent[0] == sent[1] == sent[2]
        check(
            case, sent[2:], [changes[2][0], changes[3][0]], reference_text(database, query, factory)
        )
        prepared = conn.execute(
            "SELECT count(*) FROM pg_prepared_statements"
            " WHERE statement LIKE '%' || 'auditstream' || '=' || '%'"
        ).fetchone()
        assert prepared == (0,)
        conn.rollback()


@pytest.mark.parametrize("cursor", list(CURSORS))
@pytest.mark.parametrize("case", list(CASES))
def test_async(database: Database, case: str, cursor: str) -> None:
    run = str(uuid.uuid4())
    query = CASES[case](run)
    factory = CURSORS[cursor][1]

    async def main() -> tuple[list[str], list[Any]]:
        conn = await AsyncAuditConnection.connect(
            database.dsn, cursor_factory=factory, prepare_threshold=0
        )
        async with conn:
            async with audit.scope(ALICE):
                await conn.execute(query)
            await conn.execute(query)
            here = "WHERE xact_id = pg_current_xact_id() ORDER BY id"
            sent = await (await conn.execute(f"SELECT query FROM sent_query {here}")).fetchall()
            actors = await (
                await conn.execute(f"SELECT actor FROM auditstream.changes {here}")
            ).fetchall()
            await conn.rollback()
            return [r[0] for r in sent], [r[0] for r in actors]

    sent, actors = asyncio.run(main())
    sync_factory = CURSORS[cursor][0]
    check(case, sent, actors, reference_text(database, query, sync_factory))


def test_stream_and_copy_take_templates(database: Database) -> None:
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn, prepare_threshold=0) as conn:
        with audit.scope(ALICE):
            rows = conn.cursor().stream(t"SELECT current_query(), {run}")
            copy = conn.cursor().copy(t"COPY {'note':i} (run, writer, body) FROM STDIN")
        with copy as writer:
            writer.write_row((run, "alice", "x"))
        [(text, _)] = list(rows)
        for sent in (text, db.sent_queries(conn)[0]):
            assert auditstream_keys(sent) == 1
            assert decode_sql(sent).actor == ALICE
        assert db.changes(conn)[0][0] == ALICE
        conn.rollback()


def test_psycopg2_refuses_a_template_inside_a_scope(database: Database) -> None:
    """DESIGN 3.3: psycopg2 cannot run a template. Inside a scope that raises
    `UnsupportedQueryError` and sends nothing; outside a scope psycopg2's own error stays."""
    import io  # noqa: PLC0415

    from auditstream import UnsupportedQueryError  # noqa: PLC0415
    from auditstream.psycopg2 import connect  # noqa: PLC0415

    conn = connect(database.dsn)
    try:
        cur = conn.cursor()
        query: Any = plain(str(uuid.uuid4()))
        with audit.scope(ALICE):
            with pytest.raises(UnsupportedQueryError, match=r"psycopg 3\.3"):
                cur.execute(query)
            with pytest.raises(UnsupportedQueryError):
                cur.executemany(query, [])
            with pytest.raises(UnsupportedQueryError):
                cur.copy_expert(t"COPY note (run) FROM STDIN", io.StringIO(""))
        assert db.sent_queries(conn) == []
        with pytest.raises(TypeError) as raised:
            cur.execute(query)
        assert not isinstance(raised.value, UnsupportedQueryError)
    finally:
        conn.close()


@pytest.mark.parametrize("fmt", ["plain", "literal"])
def test_template_values_never_override_the_scope(database: Database, fmt: str) -> None:
    """F-012: `ClientCursor` merges `{v}` and `{v:l}` values into the text client-side. Whatever
    a value holds, the scope's tag stays last and alone and the scope's actor is recorded
    (spec/transport.md, "Statements that already carry a tag")."""
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn, cursor_factory=ClientCursor) as conn:
        cur = conn.cursor()
        with audit.scope(ALICE):
            for v in BAIT:
                if fmt == "plain":
                    cur.execute(
                        t"INSERT INTO note (run, writer, body) VALUES ({run}, 'alice', {v})"
                    )
                else:
                    cur.execute(
                        t"INSERT INTO note (run, writer, body) VALUES ({run:l}, 'alice', {v:l})"
                    )
        sent = db.sent_queries(conn)
        assert len(sent) == len(BAIT)
        for text in sent:
            assert text.endswith(TAG_ALICE), text
            assert auditstream_keys(text) == 1, text
        assert recorded_ids(db.changes(conn)) == ["alice"] * len(BAIT)
        stored = db.rows(conn, "SELECT body FROM note WHERE run = %s ORDER BY id", (run,))
        assert stored == [(value,) for value in BAIT]
        conn.rollback()
