"""Fixtures shared by every test directory, registered once by `tests/conftest.py`.

Registered once, a session fixture runs once per session: `database` resets the database a
single time, whichever directories the session collects. Imports of psycopg stay inside the
fixtures, so that the unit tests never need the driver.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from tests.support.db import Database


@pytest.fixture(scope="session")
def database() -> Database:
    """The reset test database with capture installed, once per test session."""
    from tests.support import db, env, spec  # noqa: PLC0415 (psycopg only when needed)

    db.reset(spec.pinned_root())
    return db.Database(
        dsn=env.test_dsn(),
        direct_dsn=db.direct_dsn(),
        pooler=env.pooler(),
        pg_major=env.pg_major(),
    )


@pytest.fixture(scope="session")
def sqlalchemy_line() -> str:
    """The SQLAlchemy version of the session, printed and checked against the line the run asks
    for: the gate and CI run the database tests on SQLAlchemy 2.0 and on 2.1, and set
    `AUDITSTREAM_TEST_SQLALCHEMY` to the line each run must use (DESIGN 4 and 7)."""
    import os  # noqa: PLC0415

    import sqlalchemy  # noqa: PLC0415

    version = sqlalchemy.__version__
    print(f"SQLAlchemy {version}")
    line = os.environ.get("AUDITSTREAM_TEST_SQLALCHEMY", "").strip()
    if line:
        assert line in ("2.0", "2.1"), f"AUDITSTREAM_TEST_SQLALCHEMY is {line!r}"
        assert version.startswith(f"{line}."), f"SQLAlchemy {version}, not {line}"
    return version
