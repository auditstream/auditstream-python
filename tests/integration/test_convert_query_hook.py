"""F-028: the private `_convert_query` override and what DESIGN 3.2 promises about it.

DESIGN 3.2: "`_convert_query` is not public API. At import, the integration checks that it
exists with the expected signature. When it does not (a future psycopg), a template inside a
scope raises `UnsupportedQueryError` instead of going out untagged. `str`, `bytes` and
`Composable` queries do not use this hook."

These tests assert that promise; they fail where it does not hold. On Python 3.14 the override
stays, for templates: it forwards whatever psycopg passes, and str queries go through unchanged.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from psycopg._cursor_base import BaseCursor

from auditstream import audit
from auditstream import psycopg as audit_psycopg
from auditstream.psycopg import AsyncAuditCursorMixin, AuditConnection, AuditCursorMixin
from tests.support.db import Database

ALICE = {"type": "user", "id": "alice"}


@pytest.fixture
def changed_private_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate a psycopg release whose private `_convert_query` takes one more argument, and
    whose `_execute_gen` passes it (the 3.3.9 body of `_execute_gen`, with that argument)."""
    original = BaseCursor._convert_query

    def convert_query(self: Any, query: Any, params: Any = None, context: Any = None) -> Any:
        return original(self, query, params)

    def execute_gen(
        self: Any, query: Any, params: Any = None, *, prepare: Any = None, binary: Any = None
    ) -> Any:
        yield from self._start_query(query)
        pgq = self._convert_query(query, params, None)
        yield from self._maybe_prepare_gen(pgq, prepare=prepare, binary=binary)
        if self._conn._pipeline:
            yield from self._conn._pipeline._communicate_gen()
        self._last_query = query
        yield from self._conn._prepared.maintain_gen(self._conn)

    monkeypatch.setattr(BaseCursor, "_convert_query", convert_query)
    monkeypatch.setattr(BaseCursor, "_execute_gen", execute_gen)


@pytest.mark.usefixtures("changed_private_signature")
def test_str_queries_survive_a_changed_private_signature(database: Database) -> None:
    with psycopg.connect(database.dsn) as plain:
        assert plain.execute("SELECT 1").fetchone() == (1,)  # plain psycopg still works
        plain.rollback()
    with AuditConnection.connect(database.dsn) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)  # outside a scope
        with audit.scope(ALICE):
            assert conn.execute("SELECT 2").fetchone() == (2,)  # inside a scope
        conn.rollback()


def test_str_queries_do_not_use_the_hook(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The override exists only where templates can use it (Python 3.14, a tested psycopg 3.3);
    # there it hands a str query to psycopg's own step and leaves its result alone.
    assert ("_convert_query" in vars(AuditCursorMixin)) is audit_psycopg._TEMPLATE_HOOK
    assert ("_convert_query" in vars(AsyncAuditCursorMixin)) is audit_psycopg._TEMPLATE_HOOK
    calls: list[Any] = []
    original = audit_psycopg._Pending.apply

    def spy(self: Any, pgq: Any) -> None:
        calls.append(pgq.query)
        original(self, pgq)

    monkeypatch.setattr(audit_psycopg._Pending, "apply", spy)
    with AuditConnection.connect(database.dsn) as conn:
        conn.execute("SELECT 1")
        with audit.scope(ALICE):
            conn.execute("SELECT 2")
        conn.rollback()
    assert calls == [], f"str queries went through the template hook: {calls!r}"
