"""Proof for audit finding F-030 (item 308-17): text returned by the public `tag_sql` must be
sent unprepared, as its docstring and the README ("What is tagged") now say. The proof sent it
through a plain psycopg 3 connection past `prepare_threshold`, which makes a tagged named
prepared statement; the gate fails on any such statement, even one made on purpose, so this test
sends it the two documented ways instead: through a plain connection with `prepare=False`, and
through an `AuditConnection` outside a scope, which keeps the tag and never prepares it
("Named prepared statements prohibition"). Both run 7 times at psycopg's default threshold of 5.
`tests/unit/test_tagging_coverage_docs.py` is the test that fails before the fix.

Everything runs in one transaction, so behind PgBouncer in transaction mode the check reads the
same server connection.
"""

from __future__ import annotations

from typing import Any

import pytest

from auditstream import audit
from auditstream.psycopg import AuditConnection
from auditstream.transport import tag_sql
from tests.support import db
from tests.support.db import Database

ALICE = {"type": "user", "id": "alice"}
TAGGED_PREPARED = (
    "SELECT name, statement FROM pg_prepared_statements"
    " WHERE statement LIKE '%%' || 'auditstream' || '=' || '%%'"
)


@pytest.mark.parametrize("kind", ["plain-prepare-false", "audited-outside-scope"])
def test_tag_sql_text_sent_as_documented_is_never_prepared(database: Database, kind: str) -> None:
    audited = kind == "audited-outside-scope"
    conn: Any = AuditConnection.connect(database.dsn) if audited else db.connect(database.dsn)
    conn.prepare_threshold = 5  # psycopg's default; the helper connection turns it off
    try:
        with audit.scope(ALICE):
            query = tag_sql("SELECT %s::int + 1")
        assert "auditstream=" in query
        for _ in range(7):
            if audited:
                assert conn.execute(query, (1,)).fetchone() == (2,)
            else:
                assert conn.execute(query, (1,), prepare=False).fetchone() == (2,)
        prepared = db.rows(conn, TAGGED_PREPARED)
        conn.rollback()
    finally:
        conn.close()
    assert prepared == [], f"tagged prepared statements: {prepared!r}"
