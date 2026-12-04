"""Proof for audit finding F-001: `_line_comment_end` (src/auditstream/_lexer.py:91-96) searches
for `\\r` and for `\\n` after every `--` comment. In a statement with LF-only (or CR-only) line
breaks, the absent character is searched to the end of the text for every comment, so the
client-side tagging of one statement costs (number of comments) x (length).

The statement `SELECT 1` followed by `--` comment lines and ending with `-- x` is valid SQL;
PostgreSQL parses it in milliseconds. An input 8 times larger must take well under 20 times as
long (linear is 8x). Each test fails on the base when the time grows quadratically.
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
SMALL = 50_000
LARGE = 8 * SMALL
MAX_RATIO = 20.0


def statement(lines: int, newline: str) -> str:
    return "SELECT 1" + newline + ("--" + newline) * lines + "-- x"


def best_time(run: Callable[[], object], repeat: int) -> float:
    best = float("inf")
    for _ in range(repeat):
        started = time.perf_counter()
        run()
        best = min(best, time.perf_counter() - started)
    return best


def assert_linear(run: Callable[[str], object], newline: str) -> None:
    small_sql, large_sql = statement(SMALL, newline), statement(LARGE, newline)
    run(small_sql)  # warm up
    small = best_time(lambda: run(small_sql), 3)
    large = best_time(lambda: run(large_sql), 1)
    ratio = large / small
    print(f"{len(small_sql)} chars: {small:.3f} s; {len(large_sql)} chars: {large:.3f} s")
    assert ratio < MAX_RATIO, (
        f"8x input took {ratio:.1f}x the time ({small:.3f} s -> {large:.3f} s): super-linear"
    )


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"], ids=["lf", "cr", "crlf-control"])
def test_f001_outgoing_is_linear_in_dash_dash_comments(newline: str) -> None:
    """`crlf-control` passes on the base: both searches stop at once there."""
    scope = Scope.build(ALICE)
    assert_linear(lambda sql: outgoing(sql, scope), newline)


@pytest.mark.parametrize("driver", ["psycopg", "psycopg2"])
@pytest.mark.parametrize("newline", ["\n", "\r"], ids=["lf", "cr"])
def test_f001_scoped_execute_is_linear_in_dash_dash_comments(
    database: Database, driver: str, newline: str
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

        assert_linear(run, newline)
    finally:
        conn.close()
