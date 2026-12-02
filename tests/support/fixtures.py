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
