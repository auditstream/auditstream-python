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
from tests.support.drivers import PREPARED_TAGS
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


# F-065: the template routes of `executemany` (sync and async) and of the async `stream` and
# `copy`. psycopg 3.3 itself cannot run `executemany` with an interpolated template (it prepares
# the statement with no parameter), so `executemany` takes an interpolation-free `Template` and
# `None` params, the one shape psycopg runs.
EXECUTEMANY_ROWS = 7
HERE = "WHERE xact_id = pg_current_xact_id() ORDER BY id"
PREPARED_TAGGED = (
    "SELECT count(*) FROM pg_prepared_statements"
    " WHERE statement LIKE '%' || 'auditstream' || '=' || '%'"
)


def interpolation_free(run: str) -> Template:
    return Template(f"INSERT INTO note (run, writer, body) VALUES ('{run}', 'alice', 'x')")


def assert_tagged(text: str) -> None:
    assert auditstream_keys(text) == 1, text
    assert text.endswith("*/"), text
    assert decode_sql(text).actor == ALICE, text


@pytest.mark.parametrize("prepare_threshold", [0, 5])
def test_sync_executemany_takes_templates(database: Database, prepare_threshold: int) -> None:
    run = str(uuid.uuid4())
    with AuditConnection.connect(database.dsn, prepare_threshold=prepare_threshold) as conn:
        with audit.scope(ALICE):
            conn.cursor().executemany(interpolation_free(run), [None] * EXECUTEMANY_ROWS)
        assert conn.prepare_threshold == prepare_threshold
        sent = db.sent_queries(conn)
        assert len(sent) == EXECUTEMANY_ROWS
        for text in sent:
            assert_tagged(text)
        assert [c[0] for c in db.changes(conn)] == [ALICE] * EXECUTEMANY_ROWS
        assert conn.execute(PREPARED_TAGGED).fetchone() == (0,)
        conn.rollback()


@pytest.mark.parametrize("prepare_threshold", [0, 5])
def test_async_executemany_takes_templates(database: Database, prepare_threshold: int) -> None:
    run = str(uuid.uuid4())

    async def main() -> tuple[list[str], list[Any], Any, Any]:
        conn = await AsyncAuditConnection.connect(database.dsn, prepare_threshold=prepare_threshold)
        async with conn:
            async with audit.scope(ALICE):
                await conn.cursor().executemany(interpolation_free(run), [None] * EXECUTEMANY_ROWS)
            threshold = conn.prepare_threshold
            sent = await (await conn.execute(f"SELECT query FROM sent_query {HERE}")).fetchall()
            actors = await (
                await conn.execute(f"SELECT actor FROM auditstream.changes {HERE}")
            ).fetchall()
            prepared = await (await conn.execute(PREPARED_TAGGED)).fetchone()
            await conn.rollback()
            return [r[0] for r in sent], [r[0] for r in actors], prepared, threshold

    sent, actors, prepared, threshold = asyncio.run(main())
    assert threshold == prepare_threshold
    assert len(sent) == EXECUTEMANY_ROWS
    for text in sent:
        assert_tagged(text)
    assert actors == [ALICE] * EXECUTEMANY_ROWS
    assert prepared == (0,)


def test_async_stream_and_copy_take_templates(database: Database) -> None:
    """The async twin of `test_stream_and_copy_take_templates`: both read the scope when they
    are called, not when they are iterated or entered."""
    run = str(uuid.uuid4())

    async def main() -> tuple[str, list[Any], list[str], list[Any], Any]:
        conn = await AsyncAuditConnection.connect(database.dsn, prepare_threshold=0)
        async with conn:
            async with audit.scope(ALICE):
                rows = conn.cursor().stream(t"SELECT current_query(), {run}")
                empty = conn.cursor().stream(t"SELECT current_query() WHERE {run} = ''")
                copy = conn.cursor().copy(t"COPY {'note':i} (run, writer, body) FROM STDIN")
            async with copy as writer:
                await writer.write_row((run, "alice", "x"))
            streamed = [r async for r in rows]
            nothing = [r async for r in empty]
            sent = await (await conn.execute(f"SELECT query FROM sent_query {HERE}")).fetchall()
            actors = await (
                await conn.execute(f"SELECT actor FROM auditstream.changes {HERE}")
            ).fetchall()
            prepared = await (await conn.execute(PREPARED_TAGGED)).fetchone()
            await conn.rollback()
            [(text, _)] = streamed
            return text, nothing, [r[0] for r in sent], [r[0] for r in actors], prepared

    text, nothing, sent, actors, prepared = asyncio.run(main())
    assert_tagged(text)
    assert nothing == []
    [copied] = sent
    assert_tagged(copied)
    assert actors == [ALICE]
    assert prepared == (0,)


def test_template_executemany_in_a_scope_at_threshold_0_is_never_prepared(
    database: Database,
) -> None:
    """F-033: a template `executemany` inside a scope (the guard taken by `_Pending.apply`),
    directly and inside an explicit pipeline, at `prepare_threshold=0`. psycopg refuses
    interpolations and parameters in `executemany`, so the template is static text."""
    run = str(uuid.uuid4())
    query = Template(f"INSERT INTO note (run, writer, body) VALUES ('{run}', 'alice', 'x')")
    with AuditConnection.connect(database.dsn, prepare_threshold=0) as conn:
        cur = conn.cursor()
        for _ in range(3):
            with audit.scope(ALICE):
                cur.executemany(query, [None] * 2)
            with conn.pipeline(), audit.scope(ALICE):
                cur.executemany(query, [None] * 2)
            assert conn.prepare_threshold == 0
            assert db.rows(conn, PREPARED_TAGS) == [(0,)]
        assert [a["id"] if a else None for a, _, _ in db.changes(conn)] == ["alice"] * 12
        conn.rollback()
