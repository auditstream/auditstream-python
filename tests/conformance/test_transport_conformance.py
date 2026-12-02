"""The transport conformance cases of the pinned specification (`spec/conformance/transport`).

Each case is one test, `test_case[<file-stem>/<case-name>]` (DESIGN 2.6):

- `encode.json` needs no database: `Scope.from_payload` builds the payload, and its canonical
  JSON, base64url and comment must equal the expected bytes, or it must raise the error class
  the case names.
- `decode.json` and `precedence.json` run against the engine's capture SQL, installed in
  PostgreSQL by its CLI: the reader is in the database, so the database is the authority. Each
  case is one transaction on `AUDITSTREAM_TEST_DSN` (the server, or PgBouncer in transaction
  mode), rolled back at the end: seed `invoice` rows 1 to 3, set the case's settings, run its
  SQL as it is, and read what `auditstream.changes` recorded for that statement.
- `active-scope.json` runs through both real integrations, inside `audit.scope(active_actor)`
  or no scope: psycopg 3 (`test_case`), an `AuditConnection` with `prepare_threshold=0` and a
  `RawCursor` (the case SQL uses `$1` and `$2`); and psycopg2 (`test_active_scope_on_psycopg2`),
  which has no server-side parameters, so `$1` and `$2` become `%s` and psycopg2 merges the
  values into the text. The `sent_query` trigger gives the exact text the server received;
  `may_send_unchanged` is checked against the text the driver sends without Auditstream.

The `capture/*.json` files are the engine's layer ("Skipping inapplicable cases" in the
conformance README): they are pinned and hash-checked by `test_fixtures.py`, and not run here.
"""

from __future__ import annotations

import contextlib
from typing import Any

import psycopg
import psycopg2.extensions
import pytest
from psycopg import RawCursor

import auditstream.psycopg2
from auditstream import (
    AuditstreamError,
    InvalidActorError,
    InvalidContextError,
    PayloadTooLargeError,
    Scope,
    audit,
)
from auditstream.psycopg import AuditConnection
from tests.support import db, spec
from tests.support.db import Database
from tests.support.drivers import PREPARED_TAGS
from tests.support.tags import auditstream_keys, run_pairs

ENCODE_ERRORS: dict[str, type[AuditstreamError]] = {
    "invalid_actor": InvalidActorError,
    "invalid_context": InvalidContextError,
    "payload_too_large": PayloadTooLargeError,
}
SEED = (
    "DELETE FROM invoice",
    "INSERT INTO invoice VALUES (1, 'open', 100, 's1'), (2, 'open', 50, 's2'),"
    " (3, 'open', 10, 's3')",
)
SET_LOCAL = "SELECT pg_catalog.set_config(%s, %s, true)"
CURRENT_ACTOR_SETTING = "SELECT current_setting('auditstream.actor', true)"


def run_encode(case: spec.Case, request: pytest.FixtureRequest) -> None:
    payload = case.input["actor"]
    expected = case.expected
    if "error" in expected:
        error = ENCODE_ERRORS[expected["error"]]
        with pytest.raises(AuditstreamError) as raised:
            Scope.from_payload(payload)
        assert type(raised.value) is error
        return
    scope = Scope.from_payload(payload)
    assert scope.json.encode("utf-8") == expected["canonical_json"].encode("utf-8")
    assert scope.encoded == expected["encoded"]
    assert scope.comment == expected["comment"]


def seed(conn: Any, sql: str) -> None:
    """`invoice` rows 1 to 3, as the cases expect them; row 1 is left out for an INSERT of it.
    `conn` is a psycopg 3 connection (nothing prepared) or a psycopg2 one."""
    statements = list(SEED)
    if sql.lstrip().upper().startswith("INSERT INTO INVOICE"):
        statements.append("DELETE FROM invoice WHERE id = 1")
    for statement in statements:
        if isinstance(conn, psycopg.Connection):
            conn.execute(statement, prepare=False)
        else:
            conn.cursor().execute(statement)


def recorded_by(conn: Any, before: int) -> list[tuple[Any, Any, Any]]:
    """`(actor, context, actor_source)` of the changes after the first `before` of the
    transaction: those the case statement wrote. It must have written at least one."""
    rows = db.changes(conn)[before:]
    assert rows, "the case statement recorded no change"
    return rows


def run_reader(case: spec.Case, request: pytest.FixtureRequest) -> None:
    """A decode or precedence case: what the engine's reader records for `input.sql`."""
    database: Database = request.getfixturevalue("database")
    sql = case.input["sql"]
    set_config = case.input.get("set_config")
    jwt_claims = case.input.get("jwt_claims")
    expected = case.expected
    with db.connect(database.dsn) as conn:
        try:
            seed(conn, sql)
            before = len(db.changes(conn))
            if set_config == "":
                # PostgreSQL reports "" once a transaction-local setting has gone. The
                # TypeScript runner commits an earlier transaction that sets it; through
                # PgBouncer in transaction mode the next transaction may run on another
                # server connection, so a savepoint in this transaction does the same.
                conn.execute("SAVEPOINT earlier")
                conn.execute(SET_LOCAL, ("auditstream.actor", '{"type":"user","id":"earlier"}'))
                conn.execute("ROLLBACK TO SAVEPOINT earlier")
                assert conn.execute(CURRENT_ACTOR_SETTING).fetchone() == ("",)
            if jwt_claims is not None:
                conn.execute(SET_LOCAL, ("request.jwt.claims", jwt_claims))
            if set_config:
                conn.execute(SET_LOCAL, ("auditstream.actor", set_config))
            conn.execute(sql)
            event = (expected["actor"], expected["context"], expected["actor_source"])
            rows = recorded_by(conn, before)
            assert rows == [event] * len(rows)
        finally:
            conn.rollback()


def run_active_scope(
    case: spec.Case, request: pytest.FixtureRequest, driver: str = "psycopg"
) -> None:
    """ "Statements that already carry a tag", through the psycopg 3 or psycopg2 integration."""
    database: Database = request.getfixturevalue("database")
    sql = case.input["sql"]
    actor = case.input["active_actor"]
    expected = case.expected
    params = ("paid", 1)
    conn: Any
    if driver == "psycopg":
        conn = AuditConnection.connect(database.dsn, prepare_threshold=0, cursor_factory=RawCursor)
        query = plain = sql
    else:
        conn = auditstream.psycopg2.connect(database.dsn)
        query = sql.replace("%", "%%").replace("$1", "%s").replace("$2", "%s")
        # What psycopg2 sends without Auditstream: a cursor of its own class.
        plain = psycopg2.extensions.cursor(conn).mogrify(query, params).decode()
    try:
        seed(conn, sql)
        before = len(db.changes(conn))
        sent_before = len(db.sent_queries(conn))
        scope = audit.scope(actor) if actor is not None else contextlib.nullcontext()
        with scope:
            conn.cursor().execute(query, params)
        assert db.rows(conn, PREPARED_TAGS) == [(0,)]

        event = (expected["actor"], expected["actor_source"])
        rows = recorded_by(conn, before)
        assert [(a, s) for a, _, s in rows] == [event] * len(rows)
        sent = db.sent_queries(conn)[sent_before:]
        assert len(sent) == 1
        text = sent[0]
        assert auditstream_keys(text) == expected["auditstream_keys"]
        pairs = run_pairs(text)
        for kept in expected["kept_pairs"]:
            assert kept in pairs
        assert (text == plain) is expected["may_send_unchanged"]
    finally:
        conn.rollback()
        conn.close()


RUNNERS = {
    "encode": run_encode,
    "decode": run_reader,
    "precedence": run_reader,
    "active-scope": run_active_scope,
}
CASES = [param for stem in RUNNERS for param in spec.case_params(f"transport/{stem}.json")]


@pytest.mark.parametrize("case", CASES)
def test_case(case: spec.Case, request: pytest.FixtureRequest) -> None:
    RUNNERS[case.id.split("/", 1)[0]](case, request)


@pytest.mark.parametrize("case", spec.case_params("transport/active-scope.json"))
def test_active_scope_on_psycopg2(case: spec.Case, request: pytest.FixtureRequest) -> None:
    """The active-scope cases through the psycopg2 integration (DESIGN 3.4, GHSA-vfwq)."""
    run_active_scope(case, request, "psycopg2")
