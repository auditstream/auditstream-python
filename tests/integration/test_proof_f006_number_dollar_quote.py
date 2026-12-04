"""Audit finding F-006: the lexer never starts a dollar quote right after a digit.

PostgreSQL's scanner ends a number (`1`) or a parameter (`$1`) before a `$`, and a following
`$$` or `$tag$` starts a dollar-quoted string. `_lexer._starts_token` reads a digit before `$` as
the continuation of an identifier, so the SDK's lexer does not (DESIGN 2.2 says "when the `$`
does not follow an identifier character"). The divergence has no consequence, because no grammar
rule accepts a constant right after a number or a parameter: every such statement is a syntax
error on the server, whatever the SDK appends. These tests keep that true on every PostgreSQL
major the SDK supports, so the lexer needs no change.

- `tests/unit/test_lexer_number_dollar_f006.py` pins the lexer's reading of `DIVERGENT`.
- `test_server_rejects_without_sdk` shows that PostgreSQL rejects every such statement.
- `test_server_rejects_through_sdk` and `test_server_rejects_placeholder_then_dollar_quote` run
  them through both drivers inside a scope. Each case names who rejects it: PostgreSQL with a
  syntax error, or the SDK first (`REFUSED_BY_SDK`), when its lexer reads the text as ending in
  a quote that never closes (F-004). Either way no actor can follow from the divergence, and a
  change of side fails the test.

The audit's proof test asserted that the lexer follows PostgreSQL here. The approved item makes
no code change, so the lexer pin asserts the opposite, and these tests guard the assumption that
keeps the divergence harmless; they pass on the base.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest

from auditstream import Scope, UnsupportedQueryError, audit
from tests.support import db, drivers
from tests.support.db import Database
from tests.support.drivers import DRIVERS

ALICE = {"type": "user", "id": "alice"}
BOB = {"type": "user", "id": "bob"}
TAG_B = f"/*auditstream='{Scope.build(BOB).encoded}'*/"

# PostgreSQL reads each of these as: a number or a parameter, then a dollar-quoted string that
# closes, then one trailing block comment (`/*c*/`). The lexer reads the `$` after the digit as
# part of the number, then opens a dollar quote at the closing delimiter that never closes.
DIVERGENT = {
    "number-dollar": "SELECT 1$$ x $$ /*c*/",
    "number-tag": "SELECT 1$a$ x $a$ /*c*/",
    "decimal-dollar": "SELECT 1.5$$ x $$ /*c*/",
    "param-dollar": "SELECT $1$$ x $$ /*c*/",
}

# Statements of the finding, and variants where a dollar quote after a number hides or exposes
# a tag for another actor: the server must reject each one.
REJECTED = {
    "number-dollar-comment": "SELECT 1$$ /*x*/ $$",
    "number-tag-comment": "SELECT 1$a$ /*x*/ $a$",
    "concat-number-dollar": "SELECT 'a' || 1$$b$$",
    "limit-number-dollar": "SELECT 1 FROM note LIMIT 1$$1$$",
    "offset-number-dollar": "SELECT 1 FROM note OFFSET 0$$1$$",
    "decimal-dollar": "SELECT 1.5$$x$$",
    "exponent-dollar": "SELECT 1e5$$x$$",
    "hex-dollar": "SELECT 0x1F$$x$$",
    "underscore-number-dollar": "SELECT 1_000$$x$$",
    "number-dollar-then-tag-b": f"SELECT 1$$ x $$ {TAG_B}",
    "number-dollar-hides-tag-b": f"SELECT 1$$ {TAG_B} $$",
    "insert-number-dollar": "INSERT INTO note (run, writer, body) VALUES ('f006', 'alice', 1$$x$$)",
}
# The statements the SDK refuses before they are sent: its lexer reads them as ending inside a
# dollar quote. PostgreSQL rejects the others.
REFUSED_BY_SDK = {
    "number-dollar-comment",
    "number-tag-comment",
    "number-dollar-then-tag-b",
    "number-dollar-hides-tag-b",
}


def _rejection(driver: str, name: str) -> type[Exception]:
    if name in REFUSED_BY_SDK:
        return UnsupportedQueryError
    return drivers.errors(driver).SyntaxError  # type: ignore[no-any-return]


@pytest.mark.parametrize("name", REJECTED | DIVERGENT)
def test_server_rejects_without_sdk(database: Database, name: str) -> None:
    sql = (REJECTED | DIVERGENT)[name]
    with db.connect(database.dsn) as conn:
        params: Any = None
        if name == "param-dollar":
            # psycopg 3 sends `%s` as `$1`, with the value bound on the server.
            sql, params = sql.replace("$1", "%s", 1), (1,)
        with pytest.raises(psycopg.errors.SyntaxError):
            conn.execute(sql, params)


@pytest.mark.parametrize("driver", DRIVERS)
@pytest.mark.parametrize("name", REJECTED)
def test_server_rejects_through_sdk(database: Database, name: str, driver: str) -> None:
    conn = drivers.connect(driver, database.dsn)
    try:
        with audit.scope(ALICE), pytest.raises(_rejection(driver, name)):
            drivers.run(conn, REJECTED[name])
        conn.rollback()
        recorded = "SELECT count(*) FROM auditstream.changes WHERE after->>'run' = 'f006'"
        assert db.rows(conn, recorded) == [(0,)]
    finally:
        conn.close()


@pytest.mark.parametrize("driver", DRIVERS)
def test_server_rejects_placeholder_then_dollar_quote(database: Database, driver: str) -> None:
    """`%s$$…$$`: psycopg 3 sends `$1$$…$$`, psycopg2 merges `1$$…$$` on the client. The SDK
    refuses both forms; `param-dollar` shows that PostgreSQL rejects them."""
    conn = drivers.connect(driver, database.dsn)
    try:
        with audit.scope(ALICE), pytest.raises(UnsupportedQueryError):
            drivers.run(conn, f"SELECT %s$$ {TAG_B} $$", (1,))
        conn.rollback()
        with audit.scope(ALICE), pytest.raises(UnsupportedQueryError):
            drivers.run(conn, f"SELECT %s$$ x $$ {TAG_B}", (1,))
    finally:
        conn.close()
