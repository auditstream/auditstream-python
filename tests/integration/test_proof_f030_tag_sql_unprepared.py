"""Proof for audit finding F-030 (item 308-17): text returned by the public `tag_sql` must be
sent unprepared, as its docstring and the README ("What is tagged") now say. The proof sent it
through a plain psycopg 3 connection past `prepare_threshold`, which makes a tagged named
prepared statement; the gate fails on any such statement, even one made on purpose, so this test
sends it each way the docs name, with `execute` and with `executemany` (which has no `prepare`
argument), and checks that nothing tagged is prepared ("Named prepared statements prohibition"):

- through an `AuditConnection` (outside a scope it keeps the tag and never prepares it);
- on a plain connection with `prepare_threshold=None`;
- `prepare=False` on a plain connection, which the docs give for `execute` only.

Each sends the text 7 times; the threshold is 5 unless the route sets it to None.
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
ROUTES = [
    ("audited", "execute"),
    ("audited", "executemany"),
    ("threshold-none", "execute"),
    ("threshold-none", "executemany"),
    ("prepare-false", "execute"),
]


@pytest.mark.parametrize(("route", "method"), ROUTES, ids=[f"{r}-{m}" for r, m in ROUTES])
def test_tag_sql_text_sent_as_documented_is_never_prepared(
    database: Database, route: str, method: str
) -> None:
    conn: Any = (
        AuditConnection.connect(database.dsn) if route == "audited" else db.connect(database.dsn)
    )
    conn.prepare_threshold = None if route == "threshold-none" else 5
    try:
        with audit.scope(ALICE):
            query = tag_sql("SELECT %s::int + 1")
        assert "auditstream=" in query
        cur = conn.cursor()
        if method == "executemany":
            cur.executemany(query, [(i,) for i in range(7)])
        else:
            for _ in range(7):
                if route == "prepare-false":
                    cur.execute(query, (1,), prepare=False)
                else:
                    cur.execute(query, (1,))
                assert cur.fetchone() == (2,)
        prepared = db.rows(conn, TAGGED_PREPARED)
        conn.rollback()
    finally:
        conn.close()
    assert prepared == [], f"tagged prepared statements: {prepared!r}"
