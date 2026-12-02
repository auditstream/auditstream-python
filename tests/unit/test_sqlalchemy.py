"""`instrument_engine` without a database (DESIGN 4): the driver checks, `UnsupportedDriverError`,
idempotence, and the import error without SQLAlchemy. Creating an engine connects to nothing."""

from __future__ import annotations

import re
import subprocess
import sys
import types
from typing import Any

import pytest
import sqlalchemy

from auditstream import errors
from auditstream.sqlalchemy import instrument_engine


@pytest.mark.parametrize("driver", ["psycopg", "psycopg2"])
def test_instrument_engine_listens_once_and_returns_the_engine(driver: str) -> None:
    engine = sqlalchemy.create_engine(f"postgresql+{driver}://")
    connect, checkout = len(engine.pool.dispatch.connect), len(engine.pool.dispatch.checkout)
    assert instrument_engine(engine) is engine
    assert instrument_engine(engine) is engine
    assert len(engine.pool.dispatch.connect) == connect + 1
    assert len(engine.pool.dispatch.checkout) == checkout + 1
    # An engine made by `execution_options` shares the pool: it is already instrumented. The
    # pool that `dispose()` puts in place keeps the listeners.
    instrument_engine(engine.execution_options(isolation_level="AUTOCOMMIT"))
    engine.dispose()
    instrument_engine(engine)
    assert len(engine.pool.dispatch.connect) == connect + 1
    assert len(engine.pool.dispatch.checkout) == checkout + 1


def stub_dbapi() -> Any:
    """A DBAPI module that is not installed: the dialect only reads these attributes."""
    return types.SimpleNamespace(paramstyle="format", __version__="99.0")


@pytest.mark.parametrize(
    ("url", "named"),
    [
        ("sqlite://", "sqlite+pysqlite"),
        ("postgresql+psycopg_async://", "postgresql+psycopg (async)"),
        ("postgresql+asyncpg://", "postgresql+asyncpg (async)"),
    ],
)
def test_other_dialects_are_refused(url: str, named: str) -> None:
    module = stub_dbapi() if "asyncpg" in url else None
    engine = sqlalchemy.create_engine(url, **({"module": module} if module else {}))
    refused = f"^{re.escape(named)} is not supported"
    with pytest.raises(errors.UnsupportedDriverError, match=refused) as info:
        instrument_engine(engine)
    assert info.value.code == "UNSUPPORTED_DRIVER"
    assert isinstance(info.value, TypeError)
    assert isinstance(info.value, errors.AuditstreamError)
    assert len(engine.pool.dispatch.checkout) == 0


def test_async_engines_are_refused() -> None:
    """An `AsyncEngine` is not an `Engine`: it is recognized by its `sync_engine` (the real one
    needs greenlet, which the dev group leaves out: it has no wheel for Python 3.15)."""
    async_engine: Any = types.SimpleNamespace(
        sync_engine=sqlalchemy.create_engine("postgresql+psycopg_async://")
    )
    with pytest.raises(errors.UnsupportedDriverError, match="async engines are not supported"):
        instrument_engine(async_engine)


def test_only_engines_are_accepted() -> None:
    pool: Any = sqlalchemy.create_engine("postgresql+psycopg://").pool
    with pytest.raises(TypeError, match="QueuePool is not a SQLAlchemy Engine") as info:
        instrument_engine(pool)
    assert not isinstance(info.value, errors.AuditstreamError)


def test_without_sqlalchemy_the_import_error_names_the_extra() -> None:
    blocked = (
        "import sys\n"
        "class Block:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] == 'sqlalchemy':\n"
        "            raise ImportError('no sqlalchemy')\n"
        "sys.meta_path.insert(0, Block())\n"
        "try:\n"
        "    import auditstream.sqlalchemy\n"
        "except ImportError as error:\n"
        "    print(error)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", blocked], capture_output=True, text=True, check=True
    ).stdout
    assert "pip install 'auditstream[sqlalchemy]'" in out
