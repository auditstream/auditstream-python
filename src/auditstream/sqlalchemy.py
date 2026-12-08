"""SQLAlchemy 2.x integration (DESIGN 4): `instrument_engine(engine)` audits every DBAPI
connection of a synchronous engine on `postgresql+psycopg` or `postgresql+psycopg2`::

    engine = instrument_engine(create_engine("postgresql+psycopg://..."))

It listens on the pool's `connect` and `checkout` events and calls the driver integration's
`instrument()` on the DBAPI connection (`auditstream.psycopg` or `auditstream.psycopg2`), so
connections opened before the call are audited at their next checkout. The events only set the
cursor class: they never read or bind an actor. The actor is read by the audited cursor when
SQLAlchemy calls `execute` or `executemany`, in the calling thread, so ORM flushes, Core,
`text()`, `exec_driver_sql`, savepoints, insertmanyvalues, bulk operations and
`engine.raw_connection()` are all tagged with the scope active when they run. With psycopg 3 a
tagged statement is never prepared on the server. Not tagged: `stream_results` and `yield_per`,
which use server-side cursors whose functions write at each `FETCH`, and the driver's `COMMIT`,
where deferred constraint triggers write; inside the transaction, `SET_CONFIG_SQL` covers both
(see `auditstream.psycopg`). Its actor holds until the transaction ends or another
`SET_CONFIG_SQL` runs, nested scopes and other users of the connection included; only a
rollback to a savepoint opened before it undoes it.
"""

from __future__ import annotations

import functools
import importlib
from collections.abc import Callable
from typing import Any

try:
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
except ImportError as error:
    raise ImportError(
        "auditstream.sqlalchemy needs SQLAlchemy 2.0.30 or newer: "
        "pip install 'auditstream-sdk[sqlalchemy]'"
    ) from error

from auditstream.errors import UnsupportedDriverError

__all__ = ["instrument_engine"]

_DRIVERS = ("psycopg", "psycopg2")


@functools.cache
def _listener(driver: str) -> Callable[..., None]:
    """The pool event listener of `driver`, one function per driver, so that an engine
    already instrumented is recognized by it."""
    # Only the engine's driver is imported.
    module = importlib.import_module(f"auditstream.{driver}")
    instrument: Callable[[Any], object] = module.instrument

    def audit_connection(dbapi_connection: Any, *_: Any) -> None:
        instrument(dbapi_connection)

    return audit_connection


def instrument_engine(engine: Engine) -> Engine:
    """Audit every connection of `engine` and return it; idempotent. Raises
    `UnsupportedDriverError` for a dialect other than `postgresql+psycopg` and
    `postgresql+psycopg2`, and for async engines."""
    _check_engine(engine)
    listener = _listener(engine.dialect.driver)
    # Read on the pool, not with `event.contains(engine, ...)`: that misses an engine made by
    # `execution_options()`, which shares the pool, and the pool `dispose()` puts in its place.
    if listener not in engine.pool.dispatch.checkout:
        # First among the connect listeners: what the dialect sends on connect is audited too.
        event.listen(engine, "connect", listener, insert=True)
        event.listen(engine, "checkout", listener)
    return engine


def _check_engine(engine: Engine) -> None:
    """Raise as `instrument_engine` does for an engine it cannot audit; registers nothing."""
    if hasattr(engine, "sync_engine"):
        raise UnsupportedDriverError(
            "async engines are not supported: use a synchronous engine on "
            "postgresql+psycopg or postgresql+psycopg2"
        )
    if not isinstance(engine, Engine):
        raise TypeError(f"{type(engine).__name__} is not a SQLAlchemy Engine")
    dialect = engine.dialect
    if dialect.name != "postgresql" or dialect.driver not in _DRIVERS or dialect.is_async:
        raise UnsupportedDriverError(
            f"{dialect.name}+{dialect.driver}{' (async)' if dialect.is_async else ''} is not "
            "supported: use postgresql+psycopg or postgresql+psycopg2"
        )
