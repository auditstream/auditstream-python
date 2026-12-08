"""The psycopg 3 integration without a database: cursor classes, `instrument`, and the
no-prepare guard. A connection that never connected stands in for a real one."""

from __future__ import annotations

import threading
from typing import Any

import psycopg
import pytest
from psycopg import AsyncCursor, ClientCursor, Cursor, RawCursor, ServerCursor, pq

from auditstream.psycopg import (
    AsyncAuditConnection,
    AsyncAuditCursorMixin,
    AuditConnection,
    AuditCursorMixin,
    _no_prepare,
    audited_cursor_class,
    instrument,
)


def offline(cls: type[Any] = psycopg.Connection) -> Any:
    """A connection object of `cls` that never reaches a server."""
    return cls(pq.PGconn.connect_start(b"host=/nonexistent-auditstream-test port=1"))


class MyCursor(ClientCursor[Any]):
    pass


def test_audited_cursor_classes_are_created_once_per_base() -> None:
    assert audited_cursor_class(Cursor) is AuditCursorMixin
    assert audited_cursor_class(AsyncCursor) is AsyncAuditCursorMixin
    for base in (ClientCursor, RawCursor, MyCursor):
        audited = audited_cursor_class(base)
        # The mixin sits right above psycopg's own Cursor: every class of `base` runs first.
        mixin_at = audited.__mro__.index(AuditCursorMixin)
        assert audited.__mro__[1:mixin_at] == base.__mro__[: base.__mro__.index(Cursor)]
        assert audited.__mro__[mixin_at + 1] is Cursor
        assert audited_cursor_class(base) is audited
        assert audited_cursor_class(audited) is audited
    with pytest.raises(TypeError, match="ServerCursor"):
        audited_cursor_class(ServerCursor)  # type: ignore[type-var]


def test_instrument_is_idempotent_and_keeps_the_factory() -> None:
    conn = offline()
    conn.cursor_factory = RawCursor
    assert instrument(conn) is conn
    factory = conn.cursor_factory
    assert instrument(conn).cursor_factory is factory
    assert issubclass(factory, RawCursor)
    assert issubclass(factory, AuditCursorMixin)
    with pytest.raises(TypeError, match="not a psycopg Connection"):
        instrument(object())  # type: ignore[type-var]


@pytest.mark.parametrize(
    ("cls", "mixin"),
    [(AuditConnection, AuditCursorMixin), (AsyncAuditConnection, AsyncAuditCursorMixin)],
)
def test_audit_connections_wrap_every_factory_they_are_given(cls: type[Any], mixin: type) -> None:
    conn = offline(cls)
    assert conn.cursor_factory is mixin
    conn.cursor_factory = ClientCursor if mixin is AuditCursorMixin else psycopg.AsyncClientCursor
    assert issubclass(conn.cursor_factory, mixin)


def test_no_prepare_is_counted_per_connection() -> None:
    conn, other = offline(), offline()
    conn.prepare_threshold = 0
    with _no_prepare(conn):
        assert conn.prepare_threshold is None
        with _no_prepare(conn):
            assert conn.prepare_threshold is None
        assert conn.prepare_threshold is None  # the outer holder is still there
        assert other.prepare_threshold == 5
    assert conn.prepare_threshold == 0


def test_no_prepare_from_many_threads_restores_the_threshold() -> None:
    conn = offline()
    conn.prepare_threshold = 2
    start = threading.Barrier(16)
    seen: list[int | None] = []

    def hold() -> None:
        start.wait()
        for _ in range(200):
            with _no_prepare(conn):
                seen.append(conn.prepare_threshold)

    threads = [threading.Thread(target=hold) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(seen) == {None}
    assert conn.prepare_threshold == 2
