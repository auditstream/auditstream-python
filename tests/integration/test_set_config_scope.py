"""F-009 (item 308-27): `SET_CONFIG_SQL` fixes the actor until the transaction ends or another
`SET_CONFIG_SQL` runs; only a rollback to a savepoint opened before it undoes it. The engine
reads `auditstream.actor` before the comment (spec/transport.md "Resolution precedence"), so a
nested scope, or another thread on a shared psycopg2 connection, records the actor that
`SET_CONFIG_SQL` set; the next transaction is tagged again.

The plan's proof test (test_f009_nested_scope_after_set_config_records_the_nested_actor) is
replaced, not added: it asserted the README's old promise, ("billing", "comment"), which the
spec rules out. These tests pin the spec's rule and pass before and after the fix;
tests/unit/test_set_config_docs_f009.py is the one that fails before it."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from auditstream import SET_CONFIG_SQL, audit
from auditstream import psycopg as apsycopg
from auditstream import psycopg2 as apsycopg2
from tests.support import db
from tests.support.db import Database

ALICE = {"type": "user", "id": "alice"}
BOB = {"type": "user", "id": "bob"}
BILLING = {"type": "service", "id": "billing"}
INSERT = "INSERT INTO note (run, writer, body) VALUES (%s, %s, 'f009')"


def recorded(conn: Any) -> list[tuple[str | None, str | None]]:
    return [(None if a is None else a["id"], source) for a, _, source in db.changes(conn)]


@pytest.fixture(params=["psycopg", "psycopg2"])
def conn(request: pytest.FixtureRequest, database: Database) -> Iterator[Any]:
    if request.param == "psycopg":
        connection: Any = apsycopg.AuditConnection.connect(database.dsn, prepare_threshold=None)
    else:
        connection = apsycopg2.connect(database.dsn)
    yield connection
    connection.rollback()
    connection.close()


def test_f009_set_config_overrides_a_nested_scope_until_the_transaction_ends(conn: Any) -> None:
    run = str(uuid.uuid4())
    cur = conn.cursor()
    with audit.scope(ALICE):
        cur.execute(INSERT, (run, "alice"))
        cur.execute(SET_CONFIG_SQL, (audit.set_config_value(),))
        cur.execute(INSERT, (run, "alice"))
        with audit.scope(BILLING):
            cur.execute(INSERT, (run, "billing"))
    assert recorded(conn) == [
        ("alice", "comment"),
        ("alice", "set_config"),
        ("alice", "set_config"),
    ]
    conn.rollback()
    with audit.scope(BILLING):  # a new transaction: the comment names the actor again
        cur.execute(INSERT, (run, "billing"))
    assert recorded(conn) == [("billing", "comment")]


def test_f009_a_rollback_to_a_savepoint_opened_before_undoes_set_config(conn: Any) -> None:
    run = str(uuid.uuid4())
    cur = conn.cursor()
    with audit.scope(ALICE):
        cur.execute("SAVEPOINT f009")
        cur.execute(SET_CONFIG_SQL, (audit.set_config_value(),))
        cur.execute("ROLLBACK TO SAVEPOINT f009")
        with audit.scope(BILLING):
            cur.execute(INSERT, (run, "billing"))
    assert recorded(conn) == [("billing", "comment")]


def test_f009_set_config_overrides_another_thread_on_a_shared_psycopg2_connection(
    database: Database,
) -> None:
    """One thread after the other on one connection: each thread has its own context (no
    concurrency is tested here), and the second records the first one's actor."""
    conn = apsycopg2.connect(database.dsn)  # psycopg2 connections are thread-safe
    try:
        run = str(uuid.uuid4())
        errors: list[BaseException] = []

        def write(actor: dict[str, str], set_config: bool) -> None:
            try:
                with audit.scope(actor):
                    cur = conn.cursor()
                    if set_config:
                        cur.execute(SET_CONFIG_SQL, (audit.set_config_value(),))
                    cur.execute(INSERT, (run, actor["id"]))
            except BaseException as exc:
                errors.append(exc)

        for actor, set_config in ((ALICE, True), (BOB, False)):  # A writes, then B
            thread = threading.Thread(target=write, args=(actor, set_config))
            thread.start()
            thread.join(30)
        assert errors == []
        assert recorded(conn) == [("alice", "set_config"), ("alice", "set_config")]
    finally:
        conn.rollback()
        conn.close()


def test_f009_a_rollback_to_a_savepoint_opened_after_keeps_set_config(conn: Any) -> None:
    run = str(uuid.uuid4())
    cur = conn.cursor()
    with audit.scope(ALICE):
        cur.execute(SET_CONFIG_SQL, (audit.set_config_value(),))
        cur.execute("SAVEPOINT f009")
        cur.execute(INSERT, (run, "alice"))
        cur.execute("ROLLBACK TO SAVEPOINT f009")
        with audit.scope(BILLING):
            cur.execute(INSERT, (run, "billing"))
    assert recorded(conn) == [("alice", "set_config")]
