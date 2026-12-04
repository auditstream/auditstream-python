"""Writes outside the tagged statement (DESIGN 8, item 308-8; audit findings F-024, F-025, F-032).

A tag lives in the text of the statement that writes: `current_query()` is what the capture
trigger reads. Some writes happen while the server runs a statement the SDK did not tag:

- a deferred constraint trigger (or any other write fired at commit) runs during the driver's
  own `COMMIT`;
- a `WITH HOLD` cursor is materialized when the transaction of its `DECLARE` commits: on an
  autocommit connection that is the `DECLARE` itself, before any `FETCH`, and outside any
  transaction that `SET_CONFIG_SQL` could live in;
- the functions a server-side cursor runs write at each `FETCH` (named cursors, SQLAlchemy
  `stream_results` and `yield_per`).

These tests pin the NULL actor in each case, and the actor `SET_CONFIG_SQL` gives in the cases it
covers (inside an explicit transaction), on psycopg 3 and psycopg2, so the docs and the behaviour
cannot drift apart. `current_query()` is NULL where a holdable cursor is materialized at commit,
so the module relaxes the test kit's `sent_query.query NOT NULL` while it runs.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy

import auditstream.psycopg2 as ap2
from auditstream import SET_CONFIG_SQL, audit
from auditstream.psycopg import AuditConnection
from auditstream.sqlalchemy import instrument_engine
from tests.support import db, drivers
from tests.support.db import Database

ALICE = {"type": "user", "id": "alice"}
COMMENT = ("alice", "comment")
SET_CONFIG = ("alice", "set_config")
NULL = (None, None)

SETUP = """
CREATE OR REPLACE FUNCTION untagged_add_note(p_run text) RETURNS integer
LANGUAGE sql VOLATILE AS $$
  INSERT INTO public.note (run, writer, body) VALUES (p_run, 'alice', 'function') RETURNING 1
$$;
CREATE TABLE IF NOT EXISTS untagged_order (id bigserial PRIMARY KEY, run text);
CREATE OR REPLACE FUNCTION untagged_order_summary() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO public.note (run, writer, body) VALUES (NEW.run, 'alice', 'deferred');
  RETURN NULL;
END
$$;
DROP TRIGGER IF EXISTS untagged_order_summary ON untagged_order;
CREATE CONSTRAINT TRIGGER untagged_order_summary AFTER INSERT ON untagged_order
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION untagged_order_summary();
ALTER TABLE sent_query ALTER COLUMN query DROP NOT NULL;
"""
TEARDOWN = """
DELETE FROM sent_query WHERE query IS NULL;
ALTER TABLE sent_query ALTER COLUMN query SET NOT NULL;
DROP TABLE IF EXISTS untagged_order;
DROP FUNCTION IF EXISTS untagged_order_summary(), untagged_add_note(text);
"""
NOTE_CHANGES = (
    "SELECT after->>'body', actor->>'id', actor_source FROM auditstream.changes"
    " WHERE table_name = 'note' AND after->>'run' = %s ORDER BY id"
)
DRIVERS = ["psycopg", "psycopg2"]
SET_CONFIG_PARAM = pytest.mark.parametrize("set_config", [False, True], ids=["plain", "set_config"])


@pytest.fixture(scope="module", autouse=True)
def write_paths(database: Database) -> Iterator[None]:
    with db.connect(database.direct_dsn, autocommit=True) as conn:
        conn.execute(SETUP)  # type: ignore[call-overload]
    yield
    with db.connect(database.direct_dsn, autocommit=True) as conn:
        conn.execute(TEARDOWN)  # type: ignore[call-overload]


def committed(database: Database, run: str) -> list[tuple[Any, ...]]:
    """`(body, actor id, actor_source)` of the committed `note` changes of `run`."""
    with db.connect(database.direct_dsn) as conn:
        return db.rows(conn, NOTE_CHANGES, (run,))


def connect(driver: str, dsn: str, *, autocommit: bool = False) -> Any:
    conn: Any = AuditConnection.connect(dsn) if driver == "psycopg" else ap2.connect(dsn)
    conn.autocommit = autocommit
    return conn


def set_actor(conn: Any) -> None:
    """`SET_CONFIG_SQL` with the active scope's actor, as the docs show it."""
    conn.cursor().execute(SET_CONFIG_SQL, (audit.set_config_value(),))


def declare_withhold(conn: Any, run: str) -> None:
    cur = conn.cursor(name=f"c_{uuid.uuid4().hex}", withhold=True)
    cur.execute("SELECT untagged_add_note(%s)", (run,))


@SET_CONFIG_PARAM
@pytest.mark.parametrize("driver", DRIVERS)
def test_f025_a_deferred_trigger_writes_at_commit_without_a_tag(
    database: Database, driver: str, set_config: bool
) -> None:
    """The driver's `COMMIT` runs the deferred trigger: its write records NULL, even inside the
    scope, unless `SET_CONFIG_SQL` set the actor in the transaction."""
    run = str(uuid.uuid4())
    conn = connect(driver, database.dsn)
    try:
        with audit.scope(ALICE):
            if set_config:
                set_actor(conn)
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO note (run, writer, body) VALUES (%s, 'alice', 'direct')", (run,)
            )
            cur.execute("INSERT INTO untagged_order (run) VALUES (%s)", (run,))
            conn.commit()
    finally:
        conn.close()
    direct, deferred = (SET_CONFIG, SET_CONFIG) if set_config else (COMMENT, NULL)
    assert committed(database, run) == [("direct", *direct), ("deferred", *deferred)]


@SET_CONFIG_PARAM
@pytest.mark.parametrize("driver", DRIVERS)
def test_f024_a_withhold_cursor_on_autocommit_writes_at_declare_without_an_actor(
    database: Database, driver: str, set_config: bool
) -> None:
    """On an autocommit connection the holdable cursor is materialized at its `DECLARE`: the
    write is committed before any `FETCH`, with a NULL actor. `SET_CONFIG_SQL` run first has no
    transaction to live in, so it does not help."""
    run = str(uuid.uuid4())
    conn = connect(driver, database.dsn, autocommit=True)
    try:
        with audit.scope(ALICE):
            if set_config:
                set_actor(conn)
            declare_withhold(conn, run)
        assert committed(database, run) == [("function", *NULL)]  # before any FETCH
    finally:
        conn.close()


@SET_CONFIG_PARAM
@pytest.mark.parametrize("driver", DRIVERS)
def test_f024_a_withhold_cursor_in_a_transaction_writes_at_commit(
    database: Database, driver: str, set_config: bool
) -> None:
    """In an explicit transaction the holdable cursor writes at `COMMIT`, not at `DECLARE` or
    `FETCH`: NULL, or the actor of `SET_CONFIG_SQL` run in that transaction."""
    run = str(uuid.uuid4())
    conn = connect(driver, database.dsn)
    try:
        with audit.scope(ALICE):
            if set_config:
                set_actor(conn)
            declare_withhold(conn, run)
            assert db.rows(conn, NOTE_CHANGES, (run,)) == []  # nothing written at DECLARE
            conn.commit()
    finally:
        conn.close()
    assert committed(database, run) == [("function", *(SET_CONFIG if set_config else NULL))]


@SET_CONFIG_PARAM
@pytest.mark.parametrize("driver", DRIVERS)
def test_f032_a_named_cursor_writes_at_fetch_without_a_tag(
    database: Database, driver: str, set_config: bool
) -> None:
    """A named cursor's function writes at `FETCH`: NULL, or the actor of `SET_CONFIG_SQL`."""
    run = str(uuid.uuid4())
    conn = connect(driver, database.dsn)
    try:
        with audit.scope(ALICE):
            if set_config:
                set_actor(conn)
            cur = conn.cursor(name=f"c_{uuid.uuid4().hex}")
            cur.execute("SELECT untagged_add_note(%s)", (run,))
            assert db.rows(conn, NOTE_CHANGES, (run,)) == []  # nothing written before FETCH
            assert cur.fetchall() == [(1,)]
            cur.close()
            conn.commit()
    finally:
        conn.close()
    assert committed(database, run) == [("function", *(SET_CONFIG if set_config else NULL))]


@SET_CONFIG_PARAM
@pytest.mark.parametrize("option", ["stream_results", "yield_per"])
@pytest.mark.parametrize("driver", DRIVERS)
def test_f032_sqlalchemy_server_side_cursors_write_at_fetch_without_a_tag(
    database: Database, driver: str, option: str, set_config: bool
) -> None:
    """`stream_results` and `yield_per` use a named cursor: the same as above, through
    SQLAlchemy, with `SET_CONFIG_SQL` sent by `exec_driver_sql` as docs/sqlalchemy.md shows."""
    run = str(uuid.uuid4())
    engine = instrument_engine(drivers.engine(driver, database.dsn))
    options: dict[str, Any] = {"stream_results": True} if option == "stream_results" else {}
    if option == "yield_per":
        options["yield_per"] = 1
    try:
        with audit.scope(ALICE), engine.begin() as conn:
            if set_config:
                conn.exec_driver_sql(SET_CONFIG_SQL, (audit.set_config_value(),))
            result = conn.execution_options(**options).execute(
                sqlalchemy.text("SELECT untagged_add_note(:run)"), {"run": run}
            )
            assert result.cursor.name  # a server-side cursor
            assert [tuple(row) for row in result] == [(1,)]
    finally:
        engine.dispose()
    assert committed(database, run) == [("function", *(SET_CONFIG if set_config else NULL))]
