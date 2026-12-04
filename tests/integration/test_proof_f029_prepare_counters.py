"""Proof for audit finding F-029 (item 308-17): tagged statements are never prepared, but psycopg
3 still counts their texts in its prepare counters, which keep `prepared_max` texts, and each
actor gives another text. With many actors the count of an untagged statement is pushed out, so
it is not prepared at the threshold. The README, docs/sqlalchemy.md and the `auditstream.psycopg`
docstring now say so; the proof asserted the untagged statement was still prepared, this test
pins the documented behaviour, and `tests/unit/test_tagging_coverage_docs.py` is the test that
fails before the fix. In every case nothing tagged is prepared.

Everything runs in one transaction, so that the check holds through PgBouncer in transaction mode
too.
"""

from __future__ import annotations

import pytest

from auditstream import audit
from auditstream.psycopg import AuditConnection
from tests.support import db
from tests.support.db import Database

UNTAGGED = "SELECT 42 AS f029_untagged"
PREPARED_LIKE = "SELECT count(*) FROM pg_prepared_statements WHERE statement LIKE %s"
SCOPED_STATEMENTS = 150  # more than psycopg's default prepared_max of 100


@pytest.mark.parametrize(
    ("distinct_actors", "untagged_prepared"),
    [(0, 1), (1, 1), (SCOPED_STATEMENTS, 0)],
    ids=["no-scoped-traffic", "one-actor", "many-actors"],
)
def test_tagged_texts_fill_the_prepare_counters(
    database: Database, distinct_actors: int, untagged_prepared: int
) -> None:
    conn = AuditConnection.connect(database.dsn)
    try:
        # psycopg's defaults, set so that a change of them in psycopg does not move the test.
        conn.prepare_threshold = 5
        conn.prepared_max = 100
        for _ in range(5):
            conn.execute(UNTAGGED)
        if distinct_actors:
            for i in range(SCOPED_STATEMENTS):
                actor = {"type": "user", "id": f"f029-{i % distinct_actors}"}
                with audit.scope(actor):
                    conn.execute("SELECT 1")
        conn.execute(UNTAGGED)  # 6th run: prepared if its count survived
        prepared = db.rows(conn, PREPARED_LIKE, ("%f029_untagged%",))
        tagged = db.rows(conn, PREPARED_LIKE, ("%auditstream" + "=%",))
        assert tagged == [(0,)]
        assert prepared == [(untagged_prepared,)], "README, psycopg 3: prepared later or never"
    finally:
        conn.rollback()
        conn.close()
