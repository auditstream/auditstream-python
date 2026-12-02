"""The environment that the gate and CI give the tests.

Every accessor fails loudly when its variable is missing or malformed: a test that cannot run
fails, it is never skipped.
"""

from __future__ import annotations

import os
from pathlib import Path

POOLERS = ("none", "pgbouncer")
PG_MAJORS = range(15, 20)


class MissingEnvironmentError(RuntimeError):
    """A variable that the test run needs is not set, or is not valid."""


def require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise MissingEnvironmentError(
            f"{name} is not set: the gate and CI set it for the database tests "
            "(locally, run them through /work/orchestrator/bin/with-db)"
        )
    return value


def admin_dsn() -> str:
    """Superuser DSN on the server itself, never through a pooler."""
    return require("AUDITSTREAM_TEST_ADMIN_DSN")


def test_dsn() -> str:
    """The DSN to test through: the server, or PgBouncer in transaction mode."""
    return require("AUDITSTREAM_TEST_DSN")


def pooler() -> str:
    value = require("AUDITSTREAM_TEST_POOLER")
    if value not in POOLERS:
        raise MissingEnvironmentError(f"AUDITSTREAM_TEST_POOLER is {value!r}, not one of {POOLERS}")
    return value


def pg_major() -> int:
    value = require("AUDITSTREAM_TEST_PG_MAJOR")
    if not value.isdigit() or int(value) not in PG_MAJORS:
        raise MissingEnvironmentError(f"AUDITSTREAM_TEST_PG_MAJOR is {value!r}, not 15 to 19")
    return int(value)


def spec_dir() -> Path:
    """The pinned specification directory (`spec/` of the release, or its `conformance/`)."""
    path = Path(require("AUDITSTREAM_SPEC_DIR"))
    if not path.is_dir():
        raise MissingEnvironmentError(f"AUDITSTREAM_SPEC_DIR is {path}, which is not a directory")
    return path


def engine_bin() -> Path:
    """The engine CLI, which installs the capture SQL."""
    path = Path(require("AUDITSTREAM_ENGINE_BIN"))
    if not (path.is_file() and os.access(path, os.X_OK)):
        raise MissingEnvironmentError(f"AUDITSTREAM_ENGINE_BIN is {path}, which is not executable")
    return path
