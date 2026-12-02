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

The `capture/*.json` files are the engine's layer ("Skipping inapplicable cases" in the
conformance README): they are pinned and hash-checked by `test_fixtures.py`, and not run here.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest

from auditstream import (
    AuditstreamError,
    InvalidActorError,
    InvalidContextError,
    PayloadTooLargeError,
    Scope,
)
from tests.support import db, spec
from tests.support.db import Database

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


def seed(conn: psycopg.Connection[Any], sql: str) -> None:
    """`invoice` rows 1 to 3, as the cases expect them; row 1 is left out for an INSERT of it."""
    for statement in SEED:
        conn.execute(statement, prepare=False)
    if sql.lstrip().upper().startswith("INSERT INTO INVOICE"):
        conn.execute("DELETE FROM invoice WHERE id = 1", prepare=False)


def recorded_by(conn: psycopg.Connection[Any], before: int) -> list[tuple[Any, Any, Any]]:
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


RUNNERS = {
    "encode": run_encode,
    "decode": run_reader,
    "precedence": run_reader,
}
CASES = [param for stem in RUNNERS for param in spec.case_params(f"transport/{stem}.json")]


@pytest.mark.parametrize("case", CASES)
def test_case(case: spec.Case, request: pytest.FixtureRequest) -> None:
    RUNNERS[case.id.split("/", 1)[0]](case, request)
