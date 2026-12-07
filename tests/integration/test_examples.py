"""The runnable examples, run as their README says against the test database (DESIGN 7)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy.engine import URL

from tests.support import db
from tests.support.db import Database

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
SQLALCHEMY = EXAMPLES / "sqlalchemy"
FLASK = EXAMPLES / "flask"


# The application role of the READMEs: step 1 creates it and names it to `--app-role`, each
# `schema.sql` grants it the orders, and step 2 runs `app.py` as it (audit finding S-066).
APP_ROLE = "app_user"
# The PgBouncer of the test servers admits only the users of its auth file, `postgres` and the
# login `app` (not a superuser). Through it, the examples run as `app`, made a member of
# `app_user` for the module: the privileges of `app_user` and nothing else.
POOLER_LOGIN = "app"


def database_url(dsn: str, drivername: str, user: str) -> str:
    """`dsn` (a URL or `key=value` conninfo) for `user`, without a password, as a SQLAlchemy
    URL, as a user exports it."""
    params = {k: str(v) for k, v in conninfo_to_dict(dsn).items()}
    params.pop("user", None)
    params.pop("password", None)
    port = params.pop("port", None)
    url = URL.create(
        drivername,
        username=user,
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
def app_login(database: Database) -> Iterator[str]:
    """Step 1 of the READMEs, as the superuser: the role `app_user` (a login, not a superuser),
    `schema.sql` with its grants, then capture from the engine CLI with `--app-role app_user`.
    The test tables are named again so that the generated script describes every captured table.
    Both examples write `public.shop_order`, and both of their `schema.sql` run. Yields the
    login the examples connect as: `app_user`, or `app`, a member of it, through PgBouncer."""
    login = POOLER_LOGIN if database.pooler == "pgbouncer" else APP_ROLE
    with db.connect(database.direct_dsn, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (db.RESET_LOCK,))
        try:
            # Roles belong to the server and outlive a run: create it once.
            if not db.rows(conn, "SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_ROLE,)):
                conn.execute(f"CREATE ROLE {APP_ROLE} LOGIN")  # type: ignore[call-overload]
            conn.execute("DROP TABLE IF EXISTS public.shop_order")
            for example in (SQLALCHEMY, FLASK):
                conn.execute((example / "schema.sql").read_text(encoding="utf-8"))  # type: ignore[call-overload]
            tables = (*db.CAPTURED_TABLES, "public.shop_order")
            sql = db.capture_sql(database.direct_dsn, tables, app_roles=(APP_ROLE,))
            conn.execute(sql)  # type: ignore[call-overload]
            if login != APP_ROLE:
                conn.execute(f"GRANT {APP_ROLE} TO {login}")  # type: ignore[call-overload]
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (db.RESET_LOCK,))
    try:
        yield login
    finally:
        if login != APP_ROLE:
            with db.connect(database.direct_dsn, autocommit=True) as conn:
                conn.execute(f"REVOKE {APP_ROLE} FROM {login}")  # type: ignore[call-overload]


def written_by(order: str) -> list[tuple[object, ...]]:
    """The context and the database user recorded for each change of `order`, in order."""
    with db.connect() as conn:
        return db.rows(
            conn,
            "SELECT context, db_user FROM auditstream.changes WHERE table_name = 'shop_order'"
            " AND record_id ->> 'id' = %s ORDER BY id",
            (order,),
        )


def not_a_superuser(login: str) -> bool:
    with db.connect() as conn:
        return db.rows(conn, "SELECT rolsuper FROM pg_roles WHERE rolname = %s", (login,)) == [
            (False,)
        ]


def run_example(example: Path, url: str) -> list[str]:
    """`python app.py` in `example`, as its README says; the lines it prints."""
    result = subprocess.run(
        [sys.executable, "app.py"],
        cwd=example,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


@pytest.mark.parametrize("drivername", ["postgresql", "postgresql+psycopg2"])
def test_sqlalchemy_example(
    database: Database, sqlalchemy_line: str, app_login: str, drivername: str
) -> None:
    """`python app.py`, run as the application role, prints the history its README shows: four
    actors through the ORM, a savepoint and Core, and NULL outside a scope. A plain URL runs it
    on psycopg 3."""
    url = database_url(database.dsn, drivername, app_login)
    header, *history = run_example(SQLALCHEMY, url)
    expected = readme_output(SQLALCHEMY)
    assert re.fullmatch(r"order \d+", header), header
    assert history == expected[1:]
    # Every change was written by the application role, and alice's insert has her context.
    changes = written_by(header.split()[1])
    assert [user for _, user in changes] == [app_login] * len(history)
    assert changes[0][0] == {"requestId": "req_1"}
    assert not_a_superuser(app_login)


@pytest.mark.parametrize("drivername", ["postgresql", "postgresql+psycopg2"])
def test_flask_example(
    database: Database, sqlalchemy_line: str, app_login: str, drivername: str
) -> None:
    """`python app.py`, run as the application role, prints what its README shows: 401 without
    a token, the exempt health check, then the order written by three requests, each with its
    own actor."""
    url = database_url(database.dsn, drivername, app_login)
    denied, health, header, *history = run_example(FLASK, url)
    expected = readme_output(FLASK)
    assert [denied, health] == expected[:2]
    assert re.fullmatch(r"order \d+", header), header
    assert history == expected[3:]
    # Each request's context: its safe X-Request-Id and the source the resolver sets, written
    # by the application role.
    assert written_by(header.split()[1]) == [
        ({"requestId": f"req_{who}-token", "source": "api"}, app_login)
        for who in ("alice", "bob", "billing")
    ]
    assert not_a_superuser(app_login)
