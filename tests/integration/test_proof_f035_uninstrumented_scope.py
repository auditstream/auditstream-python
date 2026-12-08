"""Proof for audit finding F-035 (item 308-17): only statements sent through an audited
connection carry the actor. A plain psycopg connection, not created through `AuditConnection` or
`instrument`, inside `audit.scope` raises nothing and records a NULL actor, as the README ("What
is tagged") and the `auditstream` module docstring now say; the audited connection is the
control. The proof asserted the actor on both; it pins the documented NULL instead, and
`tests/unit/test_tagging_coverage_docs.py` is the test that fails before the fix.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from auditstream import audit
from auditstream.psycopg import AuditConnection
from tests.support import db
from tests.support.db import Database

ALICE = {"type": "user", "id": "alice"}


@pytest.mark.parametrize(("kind", "expected"), [("audited", ALICE), ("plain-psycopg", None)])
def test_only_an_audited_connection_carries_the_scope(
    database: Database, kind: str, expected: Any
) -> None:
    conn: Any = (
        AuditConnection.connect(database.dsn) if kind == "audited" else db.connect(database.dsn)
    )
    run = str(uuid.uuid4())
    try:
        with audit.scope(ALICE):
            conn.execute(
                "INSERT INTO note (run, writer, body) VALUES (%s, %s, %s)", (run, "alice", run)
            )
        actors = [actor for actor, _, _ in db.changes(conn)]
        assert actors == [expected], f"{kind}: recorded {actors}"
    finally:
        conn.rollback()
        conn.close()
