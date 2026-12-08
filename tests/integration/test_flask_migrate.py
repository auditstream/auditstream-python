"""Flask-Migrate end to end with the Alembic revision of the engine CLI (DESIGN 5, 6 and 7).

In a temporary project holding `tests/support/migrate_app.py` as `app.py`, on a fresh database:

1. `flask db init`, revision `0001` creating `invoice` (`flask db migrate`), `flask db upgrade`;
2. `$AUDITSTREAM_ENGINE_BIN init --migrations alembic --table public.invoice --out
   migrations/versions` (the gate builds this CLI from the last #307 item);
3. one head, the new revision, with `down_revision == "0001"`;
4. `flask db upgrade` applies it, with the extension's instrumented engines and no scope;
5. a request as `usr_42` writes an invoice, recorded with `usr_42` and source `comment`.

The database is created for the test with the superuser DSN, so that the revisions run on an
empty `public` schema, and everything runs on its direct DSN: the tests never rely on PgBouncer
routing to a database created at run time (DESIGN 7), and migrations run on a direct connection.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from alembic.script import ScriptDirectory

from tests.support import db, env, migrate_app
from tests.support.db import Database
from tests.support.drivers import DRIVERS

pytestmark = pytest.mark.usefixtures("sqlalchemy_line")

SCHEMES = {"psycopg": "postgresql+psycopg", "psycopg2": "postgresql+psycopg2"}


@pytest.fixture
def fresh_url(database: Database) -> Iterator[str]:
    """The direct URL of a new, empty database, dropped after the test."""
    name = f"migrate_{uuid.uuid4().hex[:12]}"
    with db.connect(database.direct_dsn, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")  # type: ignore[arg-type]
    try:
        yield urlsplit(database.direct_dsn)._replace(path=f"/{name}").geturl()
    finally:
        with db.connect(database.direct_dsn, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE {name} WITH (FORCE)")  # type: ignore[arg-type]


def run(command: list[str], cwd: Path, extra_env: dict[str, str]) -> str:
    """The output of `command` in `cwd`, without the gate's `AUDITSTREAM_*` variables (the
    engine's own would win over its flags); fails with its output when it fails."""
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("AUDITSTREAM_")}
    result = subprocess.run(
        command,
        cwd=cwd,
        env=child_env | extra_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"{' '.join(command)}: {result.stdout}{result.stderr}"
    return result.stdout


@pytest.mark.parametrize("driver", DRIVERS)
def test_flask_db_upgrade_applies_the_engine_revision_and_requests_record_their_actor(
    driver: str, fresh_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_url = fresh_url.replace("postgresql", SCHEMES[driver], 1)
    app_env = {"MIGRATE_APP_DATABASE_URL": app_url}
    shutil.copy(migrate_app.__file__, tmp_path / "app.py")

    def flask_db(*args: str) -> str:
        command = [sys.executable, "-m", "flask", "--app", "app:create_app()", "db", *args]
        return run(command, tmp_path, app_env)

    # 1. The application's own first revision.
    flask_db("init")
    flask_db("migrate", "-m", "create invoice", "--rev-id", "0001")
    flask_db("upgrade")

    # 2. The engine's revision, next to it.
    engine = str(env.engine_bin())
    out = tmp_path / "migrations" / "versions"
    before = set(out.glob("*.py"))
    run(
        [engine, "init", "--migrations", "alembic", "--table", "public.invoice", "--out", str(out)],
        tmp_path,
        {"DATABASE_URL": fresh_url},
    )
    written = sorted(set(out.glob("*.py")) - before)
    assert len(written) == 1, written
    assert written[0].name.endswith("_auditstream.py")

    # 3. One head: the engine's revision, chained on 0001.
    scripts = ScriptDirectory(str(tmp_path / "migrations"))
    heads = scripts.get_heads()
    assert len(heads) == 1, heads
    head = scripts.get_revision(heads[0])
    assert head is not None
    assert head.down_revision == "0001"
    assert Path(head.path) == written[0]

    # 4. Applied by Flask-Migrate, outside any request: nothing recorded yet.
    flask_db("upgrade")
    assert flask_db("current").split()[0] == head.revision
    with db.connect(fresh_url) as conn:
        assert db.rows(conn, "SELECT count(*) FROM auditstream.changes") == [(0,)]

    # 5. A request writes with its actor. (No tagged statement is prepared: the gate's log scan.)
    monkeypatch.setenv("MIGRATE_APP_DATABASE_URL", app_url)
    app = migrate_app.create_app()
    try:
        response = app.test_client().post("/invoices/INV-1", headers={migrate_app.ACTOR: "usr_42"})
        assert response.status_code == 201, response.text
        with db.connect(fresh_url) as conn:
            recorded = db.rows(
                conn,
                "SELECT table_name, op, after->>'number', actor, actor_source"
                " FROM auditstream.changes ORDER BY id",
            )
            assert recorded == [
                ("invoice", "INSERT", "INV-1", {"type": "user", "id": "usr_42"}, "comment")
            ]
    finally:
        with app.app_context():
            migrate_app.db.engine.dispose()
