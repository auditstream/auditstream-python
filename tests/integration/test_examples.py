"""The runnable examples, run as their README says against the test database (DESIGN 7)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy.engine import URL

from tests.support import db
from tests.support.db import Database

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
SQLALCHEMY = EXAMPLES / "sqlalchemy"


def database_url(dsn: str, drivername: str) -> str:
    """`dsn` (a URL or `key=value` conninfo) as a SQLAlchemy URL, as a user exports it."""
    params = {k: str(v) for k, v in conninfo_to_dict(dsn).items()}
    port = params.pop("port", None)
    url = URL.create(
        drivername,
        username=params.pop("user", None),
        password=params.pop("password", None),
        host=params.pop("host", None),
        port=int(port) if port else None,
        database=params.pop("dbname", None),
        query=params,
    )
    return url.render_as_string(hide_password=False)


def readme_output(example: Path) -> list[str]:
    """The lines of the output the example's README shows (its `text` block)."""
    block = re.search(
        r"```text\n(.*?)```", (example / "README.md").read_text(encoding="utf-8"), re.S
    )
    assert block is not None, f"no text block in {example}/README.md"
    return block[1].splitlines()


@pytest.fixture(scope="module")
def shop_order(database: Database) -> None:
    """Step 1 of the README: `schema.sql`, then capture from the engine CLI. The test tables are
    named again so that the generated script describes every captured table."""
    with db.connect(database.direct_dsn, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (db.RESET_LOCK,))
        try:
            conn.execute("DROP TABLE IF EXISTS public.shop_order")
            conn.execute((SQLALCHEMY / "schema.sql").read_text(encoding="utf-8"))  # type: ignore[call-overload]
            tables = (*db.CAPTURED_TABLES, "public.shop_order")
            conn.execute(db.capture_sql(database.direct_dsn, tables))  # type: ignore[call-overload]
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (db.RESET_LOCK,))


@pytest.mark.parametrize("drivername", ["postgresql", "postgresql+psycopg2"])
def test_sqlalchemy_example(
    database: Database, sqlalchemy_line: str, shop_order: None, drivername: str
) -> None:
    """`python app.py` prints the history its README shows: four actors through the ORM, a
    savepoint and Core, and NULL outside a scope. A plain URL runs it on psycopg 3."""
    url = database_url(database.dsn, drivername)
    result = subprocess.run(
        [sys.executable, "app.py"],
        cwd=SQLALCHEMY,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    header, *history = result.stdout.splitlines()
    expected = readme_output(SQLALCHEMY)
    assert re.fullmatch(r"order \d+", header), result.stdout
    assert history == expected[1:]
    # The context of alice's scope is recorded with her insert.
    with db.connect() as conn:
        rows = db.rows(
            conn,
            "SELECT context FROM auditstream.changes WHERE table_name = 'shop_order'"
            " AND op = 'INSERT' AND record_id ->> 'id' = %s",
            (header.split()[1],),
        )
    assert rows == [({"requestId": "req_1"},)]
