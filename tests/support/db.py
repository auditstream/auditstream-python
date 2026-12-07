"""Database fixtures: reset the test objects and install capture with the real engine CLI.

The database under test is the one of `AUDITSTREAM_TEST_DSN`, so tests never depend on
PgBouncer routing to a database created at run time. Setup runs on a "direct" DSN to that same
database, built from the superuser DSN of the server.

Helper connections never prepare a statement (`prepare_threshold=None`): the gate fails on any
prepared statement whose text carries a tag, including ones a test makes on purpose. Helper
queries that look for tags build the pattern as `'auditstream' || '='`.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import psycopg
from psycopg.conninfo import conninfo_to_dict

from tests.support import env, spec

# pg_advisory_lock key of the reset: "auditstr" in ASCII.
RESET_LOCK = 0x6175646974737472
CAPTURED_TABLES = ("public.invoice", "public.line_item", "public.note")

# Objects of the tests themselves. `note` holds the rows of integration tests: `run` is a UUID
# per test and `writer` the actor ID the test expects, written by the same statement. The
# statement trigger copies the text the server received (current_query()) into `sent_query`.
TEST_OBJECTS = """
CREATE TABLE note (id bigserial PRIMARY KEY, run text, writer text, body text);
CREATE TABLE sent_query (
  id bigserial PRIMARY KEY,
  xact_id xid8 NOT NULL DEFAULT pg_current_xact_id(),
  table_name text NOT NULL,
  query text NOT NULL
);
CREATE FUNCTION record_sent_query() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO public.sent_query (table_name, query) VALUES (TG_TABLE_NAME, current_query());
  RETURN NULL;
END
$$;
CREATE TRIGGER record_sent_query AFTER INSERT OR UPDATE OR DELETE ON invoice
  FOR EACH STATEMENT EXECUTE FUNCTION record_sent_query();
CREATE TRIGGER record_sent_query AFTER INSERT OR UPDATE OR DELETE ON line_item
  FOR EACH STATEMENT EXECUTE FUNCTION record_sent_query();
CREATE TRIGGER record_sent_query AFTER INSERT OR UPDATE OR DELETE ON note
  FOR EACH STATEMENT EXECUTE FUNCTION record_sent_query();
"""

DROP_OBJECTS = """
DROP SCHEMA IF EXISTS auditstream CASCADE;
DROP TABLE IF EXISTS line_item, invoice, note, sent_query CASCADE;
DROP FUNCTION IF EXISTS record_sent_query() CASCADE;
"""


class SetupError(RuntimeError):
    """The test database could not be prepared."""


@dataclass(frozen=True)
class Database:
    """The prepared test database."""

    dsn: str
    direct_dsn: str
    pooler: str
    pg_major: int


def direct_dsn() -> str:
    """The superuser DSN of the server, on the database of `AUDITSTREAM_TEST_DSN`.

    A URL, which both psycopg and the engine CLI read (the CLI rejects `key=value` strings).
    """
    target = conninfo_to_dict(env.test_dsn())
    params = {k: str(v) for k, v in conninfo_to_dict(env.admin_dsn()).items()}
    dbname = target.get("dbname") or target.get("user") or params.get("dbname") or "postgres"
    user = quote(params.pop("user", ""), safe="")
    password = params.pop("password", "")
    if password:
        user += ":" + quote(password, safe="")
    host = params.pop("host", "")
    if ":" in host:
        host = f"[{host}]"
    port = params.pop("port", "")
    params.pop("dbname", None)
    netloc = (f"{user}@" if user else "") + host + (f":{port}" if port else "")
    query = f"?{urlencode(params)}" if params else ""
    return f"postgresql://{netloc}/{quote(str(dbname), safe='')}{query}"


def connect(dsn: str | None = None, **kwargs: Any) -> psycopg.Connection[Any]:
    """A helper connection (the test DSN by default) that never prepares a statement."""
    conn = psycopg.connect(dsn or env.test_dsn(), **kwargs)
    conn.prepare_threshold = None
    return conn


def kit_schema(root: Path) -> list[str]:
    """The `CREATE` statements of the capture kit (`invoice`, `line_item`), without repeats."""
    statements: list[str] = []
    for case in spec.load_cases("capture/kit-t1-t9.json", root=root):
        for part in case.input["schema_sql"].split(";"):
            statement = part.strip()
            if statement and statement not in statements:
                statements.append(statement)
    if not statements:
        raise SetupError("capture/kit-t1-t9.json holds no schema")
    return statements


def capture_sql(
    dsn: str, tables: tuple[str, ...] = CAPTURED_TABLES, app_roles: tuple[str, ...] = ()
) -> str:
    """The capture SQL that the engine CLI generates for `tables` (`--dry-run`), granting each of
    `app_roles` (`--app-role`) the reading of the history."""
    command = [str(env.engine_bin()), "init", "--migrations", "sql", "--dry-run", "--quiet"]
    for table in tables:
        command += ["--table", table]
    for role in app_roles:
        command += ["--app-role", role]
    # The engine's own variables (AUDITSTREAM_DATABASE_URL, AUDITSTREAM_CONFIG, ...) would win
    # over DATABASE_URL and the flags, and an empty working directory means that no
    # auditstream.toml is read and nothing is written.
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("AUDITSTREAM_")}
    child_env["DATABASE_URL"] = dsn
    with tempfile.TemporaryDirectory(prefix="auditstream-init-") as cwd:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=child_env,
            capture_output=True,
            text=True,
            check=False,
        )
    if result.returncode != 0 or "BEGIN;" not in result.stdout:
        raise SetupError(f"{' '.join(command)} failed ({result.returncode}): {result.stderr}")
    return result.stdout


def reset(root: Path) -> None:
    """Drop and recreate the test objects, then install capture with the engine CLI."""
    dsn = direct_dsn()
    with connect(dsn, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (RESET_LOCK,))
        try:
            conn.execute(DROP_OBJECTS)
            for statement in kit_schema(root):
                conn.execute(statement)  # type: ignore[call-overload]
            conn.execute(TEST_OBJECTS)
            # The script has its own BEGIN and COMMIT: one execute, no parameters.
            conn.execute(capture_sql(dsn))  # type: ignore[call-overload]
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (RESET_LOCK,))


def rows(conn: Any, query: str, params: Any = None) -> list[tuple[Any, ...]]:
    """The rows of `query` on a psycopg 3 or a psycopg2 connection, as tuples."""
    cur = conn.cursor()
    cur.execute(query, params)
    return [tuple(row.values() if isinstance(row, dict) else row) for row in cur.fetchall()]


def changes(conn: Any) -> list[tuple[Any, Any, Any]]:
    """`(actor, context, actor_source)` of the rows of the current transaction, in order."""
    return rows(
        conn,
        "SELECT actor, context, actor_source FROM auditstream.changes"
        " WHERE xact_id = pg_current_xact_id() ORDER BY id",
    )


def sent_queries(conn: Any) -> list[str]:
    """The texts the server received for writes of the current transaction, in order."""
    query = "SELECT query FROM sent_query WHERE xact_id = pg_current_xact_id() ORDER BY id"
    return [row[0] for row in rows(conn, query)]


def actor_json(actor: dict[str, Any]) -> str:
    """An actor as the JSON text of `set_config('auditstream.actor', …)`."""
    return json.dumps(actor, separators=(",", ":"))


def misattributed(conn: Any, run: str, expected: int, actor_of: Callable[[str], Any]) -> list[str]:
    """What is wrong with the `note` rows of `run` (DESIGN 7), as messages; empty when right.

    Every change must carry the whole actor `actor_of(writer)` of the `writer` its statement
    wrote: `writer` NULL means no scope, so the actor must be NULL too, and any other actor, or
    a NULL actor where one was expected, is wrong. The number of changes must be `expected`.
    """
    found = rows(
        conn,
        "SELECT after->>'writer', actor, actor_source FROM auditstream.changes"
        " WHERE table_name = 'note' AND after->>'run' = %s ORDER BY id",
        (run,),
    )
    problems = [] if len(found) == expected else [f"{len(found)} rows for {run}, not {expected}"]
    for writer, actor, source in found:
        want = None if writer is None else actor_of(writer)
        if actor != want or source != (None if writer is None else "comment"):
            problems.append(f"writer {writer!r} recorded as {actor!r} ({source})")
    return problems
