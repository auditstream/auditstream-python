"""The two drivers the suites run on: psycopg 3 and psycopg2, each with its audited connection.

psycopg 3 connections prepare from the first execution (`prepare_threshold=0`), so that any
tagged statement that reached the server prepared would show in `pg_prepared_statements`.
psycopg2 never prepares on the server.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

DRIVERS = ("psycopg", "psycopg2")
PREPARED_TAGS = (
    "SELECT count(*) FROM pg_prepared_statements"
    " WHERE statement LIKE '%' || 'auditstream' || '=' || '%'"
)


def connect(driver: str, dsn: str) -> Any:
    """An audited connection of `driver`, not in autocommit mode."""
    if driver == "psycopg":
        from auditstream.psycopg import AuditConnection  # noqa: PLC0415

        return AuditConnection.connect(dsn, prepare_threshold=0)
    import auditstream.psycopg2  # noqa: PLC0415

    return auditstream.psycopg2.connect(dsn)


def run(conn: Any, query: Any, params: Any = None) -> Any:
    """`query` executed on a new cursor of `conn`, which is returned."""
    cur = conn.cursor()
    cur.execute(query, params)
    return cur


def errors(driver: str) -> Any:
    """The `errors` module of `driver`."""
    if driver == "psycopg":
        import psycopg.errors  # noqa: PLC0415

        return psycopg.errors
    import psycopg2.errors  # noqa: PLC0415

    return psycopg2.errors


class Psycopg2Pool:
    """psycopg2's `ThreadedConnectionPool` of audited connections, made to wait for a free
    connection as `psycopg_pool.ConnectionPool` does (psycopg2's raises instead), with the
    part of its interface the tests use."""

    def __init__(self, dsn: str, size: int) -> None:
        from psycopg2.pool import ThreadedConnectionPool  # noqa: PLC0415

        from auditstream.psycopg2 import AuditConnection  # noqa: PLC0415

        self._pool = ThreadedConnectionPool(size, size, dsn, connection_factory=AuditConnection)
        self._free = threading.Condition()
        self._size = size
        self._used = 0
        self._waiting = 0

    def get_stats(self) -> dict[str, int]:
        with self._free:
            return {"requests_waiting": self._waiting}

    @contextmanager
    def connection(self) -> Iterator[Any]:
        """A connection, committed when the block ends (rolled back on an error)."""
        with self._free:
            self._waiting += 1
            self._free.wait_for(lambda: self._used < self._size)
            self._waiting -= 1
            self._used += 1
        conn = self._pool.getconn()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            self._pool.putconn(conn)
            with self._free:
                self._used -= 1
                self._free.notify()

    def __enter__(self) -> Psycopg2Pool:
        return self

    def __exit__(self, *_: object) -> None:
        self._pool.closeall()


def pool(driver: str, dsn: str, size: int) -> Any:
    """A pool of `size` audited connections of `driver`, to use with `with`."""
    if driver == "psycopg":
        from psycopg_pool import ConnectionPool  # noqa: PLC0415

        from auditstream.psycopg import AuditConnection  # noqa: PLC0415

        return ConnectionPool(
            dsn,
            min_size=size,
            max_size=size,
            connection_class=AuditConnection,
            kwargs={"prepare_threshold": 0},
            open=False,
        )
    return Psycopg2Pool(dsn, size)


def engine(driver: str, dsn: str, **kwargs: Any) -> Any:
    """A SQLAlchemy engine of `driver` on `dsn`, not instrumented. psycopg 3 connections
    prepare from the first execution, as those of `connect`."""
    import sqlalchemy  # noqa: PLC0415
    from psycopg.conninfo import conninfo_to_dict  # noqa: PLC0415

    # The dialect calls `connect("", **connect_args)`: the DSN goes as keywords.
    connect_args: dict[str, Any] = conninfo_to_dict(dsn)
    if driver == "psycopg":
        connect_args["prepare_threshold"] = 0
    connect_args |= kwargs.pop("connect_args", {})
    return sqlalchemy.create_engine(f"postgresql+{driver}://", connect_args=connect_args, **kwargs)
