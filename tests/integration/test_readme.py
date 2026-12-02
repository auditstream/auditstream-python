"""The README quick start, run against PostgreSQL: what it says is sent and recorded is."""

from __future__ import annotations

from pathlib import Path

from auditstream import audit
from auditstream.psycopg import AuditConnection
from tests.support import db
from tests.support.db import Database

README = Path(__file__).resolve().parents[2] / "README.md"
SENT = (
    "UPDATE invoice SET status = $1 WHERE id = $2"
    " /*auditstream='eyJ0eXBlIjoidXNlciIsImlkIjoidXNyXzQyIn0'*/"
)
RECORDED = '{"id": "usr_42", "type": "user"}'
PREPARED_TAGS = (
    "SELECT count(*) FROM pg_prepared_statements"
    " WHERE statement LIKE '%' || 'auditstream' || '=' || '%'"
)


def test_readme_shows_what_is_sent_and_recorded() -> None:
    text = README.read_text(encoding="utf-8")
    assert SENT in text
    assert f"`{RECORDED}` and `comment`" in text


def test_quick_start(database: Database) -> None:
    # As in the README, with prepare_threshold=0 to show that the statement is still not
    # prepared, and in a transaction rolled back at the end, so no other test sees the row.
    with AuditConnection.connect(database.dsn, prepare_threshold=0) as conn:
        try:
            conn.execute("DELETE FROM invoice WHERE id = 1", prepare=False)
            conn.execute("INSERT INTO invoice VALUES (1, 'open', 100, 's1')", prepare=False)
            with audit.scope({"type": "user", "id": "usr_42"}):
                conn.execute("UPDATE invoice SET status = %s WHERE id = %s", ("paid", 1))
            assert db.sent_queries(conn)[-1] == SENT
            row = conn.execute(
                "SELECT actor::text, actor_source FROM auditstream.changes"
                " WHERE xact_id = pg_current_xact_id() ORDER BY id DESC LIMIT 1",
                prepare=False,
            ).fetchone()
            assert row == (RECORDED, "comment")
            assert conn.execute(PREPARED_TAGS, prepare=False).fetchone() == (0,)
        finally:
            conn.rollback()
