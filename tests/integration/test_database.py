"""The database scaffolding: reset, capture installed by the engine CLI, and the helpers."""

from __future__ import annotations

import uuid

from tests.support import db, env, spec
from tests.support.db import Database

ACTOR = {"type": "user", "id": "usr_42"}


def test_tests_and_setup_reach_the_same_database(database: Database) -> None:
    with db.connect() as conn, db.connect(database.direct_dsn) as direct:
        name = conn.execute("SELECT current_database()").fetchone()
        assert name == direct.execute("SELECT current_database()").fetchone()
        assert direct.execute("SHOW server_version_num").fetchone()[0][:2] == str(  # type: ignore[index]
            database.pg_major
        )


def test_a_write_without_an_actor_records_null(database: Database) -> None:
    run = str(uuid.uuid4())
    with db.connect(database.dsn) as conn:
        conn.execute("INSERT INTO note (run, writer, body) VALUES (%s, NULL, 'x')", (run,))
        assert db.changes(conn) == [(None, None, None)]
        conn.rollback()


def test_a_write_under_set_config_records_the_actor(database: Database) -> None:
    run = str(uuid.uuid4())
    with db.connect(database.dsn) as conn:
        conn.execute(
            "SELECT pg_catalog.set_config('auditstream.actor', %s, true)", (db.actor_json(ACTOR),)
        )
        conn.execute("INSERT INTO note (run, writer, body) VALUES (%s, 'usr_42', 'x')", (run,))
        conn.execute("UPDATE note SET body = 'y' WHERE run = %s", (run,))
        assert db.changes(conn) == [(ACTOR, None, "set_config")] * 2
        conn.rollback()


def test_the_text_the_server_received_is_recorded(database: Database) -> None:
    text = "UPDATE invoice SET status = 'paid' WHERE id = -1 /* route='/x' */"
    with db.connect(database.dsn) as conn:
        conn.execute(text)  # type: ignore[call-overload]
        conn.execute("DELETE FROM line_item WHERE id = -1")
        assert db.sent_queries(conn) == [text, "DELETE FROM line_item WHERE id = -1"]
        conn.rollback()


def test_helper_connections_prepare_nothing(database: Database) -> None:
    with db.connect(database.dsn) as conn:
        for _ in range(10):
            conn.execute("SELECT count(*) FROM note WHERE run = %s", ("none",))
        prepared = conn.execute("SELECT count(*) FROM pg_prepared_statements").fetchone()
        assert prepared == (0,)
        conn.rollback()


def test_reset_can_run_again(database: Database) -> None:
    # The engine's owner role survives the first reset; the second install must accept it.
    db.reset(spec.pinned_root())
    with db.connect(database.dsn) as conn:
        conn.execute("INSERT INTO note (run, body) VALUES ('again', 'x')")
        assert db.changes(conn) == [(None, None, None)]
        conn.rollback()


def test_the_pooler_is_the_one_announced(database: Database) -> None:
    assert database.pooler == env.pooler()
    with db.connect(database.dsn) as conn:
        port = conn.info.port
    with db.connect(database.direct_dsn) as direct:
        direct_port = direct.info.port
    assert (port != direct_port) is (database.pooler == "pgbouncer")
