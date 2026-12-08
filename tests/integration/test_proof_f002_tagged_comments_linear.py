"""Proof for audit finding F-002: `_dropped_start` (src/auditstream/transport.py:337-349)
evaluates `sql[span.end:].strip(SQL_WHITESPACE)`, a copy of the rest of the statement, once for
every emptied `auditstream` comment of the trailing run. A statement ending with many such
comments therefore costs (number of comments) x (length) to retag on the client.

`SELECT 1` followed by `/*auditstream='x'*/` comments is valid SQL. An input 8 times larger must
take well under 20 times as long (linear is 8x). Each test fails on the base when the time grows
quadratically. The control, the same number of comments without an `auditstream` key, passes.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import pytest

from auditstream import Scope, audit
from auditstream import psycopg as audit_psycopg
from auditstream import psycopg2 as audit_psycopg2
from auditstream.transport import outgoing
from tests.support.db import Database

ALICE = {"type": "user", "id": "alice"}
SMALL = 10_000
LARGE = 8 * SMALL
MAX_RATIO = 20.0
COMMENTS = {
    "invalid-tag": " /*auditstream='x'*/",
    "other-actor": " /*auditstream='" + Scope.build({"type": "user", "id": "bob"}).encoded + "'*/",
    "no-key-control": " /*application='x'*/",
}


def statement(comment: str, count: int) -> str:
    return "SELECT 1" + comment * count


def best_time(run: Callable[[], object], repeat: int) -> float:
    best = float("inf")
    for _ in range(repeat):
        started = time.perf_counter()
        run()
        best = min(best, time.perf_counter() - started)
    return best


def assert_linear(run: Callable[[str], object], comment: str) -> None:
    small_sql, large_sql = statement(comment, SMALL), statement(comment, LARGE)
    run(small_sql)  # warm up
    small = best_time(lambda: run(small_sql), 3)
    large = best_time(lambda: run(large_sql), 1)
    ratio = large / small
    print(f"{len(small_sql)} chars: {small:.3f} s; {len(large_sql)} chars: {large:.3f} s")
    assert ratio < MAX_RATIO, (
        f"8x input took {ratio:.1f}x the time ({small:.3f} s -> {large:.3f} s): super-linear"
    )


@pytest.mark.parametrize("kind", list(COMMENTS))
def test_f002_outgoing_is_linear_in_tagged_comments(kind: str) -> None:
    """`no-key-control` passes on the base: no comment is emptied there."""
    scope = Scope.build(ALICE)
    assert_linear(lambda sql: outgoing(sql, scope), COMMENTS[kind])


@pytest.mark.parametrize("driver", ["psycopg", "psycopg2"])
@pytest.mark.parametrize("kind", ["invalid-tag", "other-actor"])
def test_f002_scoped_execute_is_linear_in_tagged_comments(
    database: Database, driver: str, kind: str
) -> None:
    """The same through the public API: one `execute` inside `audit.scope`."""
    conn: Any
    if driver == "psycopg":
        conn = audit_psycopg.AuditConnection.connect(database.dsn, autocommit=True)
    else:
        conn = audit_psycopg2.connect(database.dsn)
        conn.autocommit = True
    try:
        cur = conn.cursor()

        def run(sql: str) -> None:
            with audit.scope(ALICE):
                cur.execute(sql)
            assert cur.fetchone() == (1,)

        assert_linear(run, COMMENTS[kind])
    finally:
        conn.close()
