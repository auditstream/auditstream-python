"""psycopg 3 integration (DESIGN 3.1 and 3.2): every statement sent inside a scope carries the
scope's tag, and no statement that may carry a tag is ever prepared on the server. Its text
still fills psycopg's prepare counters (`prepared_max` texts): with many actors, the counts of
untagged statements are pushed out, and those are prepared later or never.

Use `AuditConnection` / `AsyncAuditConnection` as the connection class, or `instrument(conn)` an
existing connection::

    conn = AuditConnection.connect(dsn)
    pool = ConnectionPool(dsn, connection_class=AuditConnection)
    apool = AsyncConnectionPool(dsn, connection_class=AsyncAuditConnection)

The actor is read when `execute`, `executemany`, `stream` or `copy` is called, in the calling
thread or task. Not tagged, as the spec asks an adapter to document: server-side cursors
(`conn.cursor(name=...)`), psycopg's own `BEGIN`, `COMMIT` and `SAVEPOINT`, and two cursors
that bypass the audited factory.

Writes made while an untagged statement runs record a NULL actor, even inside a scope:
deferred constraint triggers and other writes fired at `COMMIT`; the functions of a `WITH HOLD`
cursor, which write when the transaction of the `DECLARE` commits, or at the `DECLARE` itself on
an autocommit connection; the functions of a server-side cursor, which write at each `FETCH`.
Inside an explicit transaction, `SET_CONFIG_SQL` sets the actor for all of them, `COMMIT`
included; an autocommit connection has no transaction for it. The actor holds until the
transaction ends or another `SET_CONFIG_SQL` runs, nested scopes and other users of the
connection (threads or tasks sharing it) included; only a rollback to a savepoint opened before
it undoes it.

A cursor
constructed directly (`ClientCursor(conn)`, `AsyncClientCursor(conn)`, `Cursor(conn)`): use
`conn.cursor()` or `audited_cursor_class(ClientCursor)(conn)`. A `cursor_factory` set on a
connection that `instrument()` configured: a pool keeps that factory for later borrowers, so a
pool takes `connection_class=AuditConnection`, whose setter audits it.

Open a pool at startup, outside any scope: its worker tasks or threads keep the context it was
opened in and run `configure` there for every later connection (worker threads inherit it with
Python 3.14 `thread_inherit_context`).

Template strings (Python 3.14, psycopg 3.3): psycopg converts the template as it would without
Auditstream, and the SQL text that results is tagged; its parameters are sent unchanged. Inside a
scope, a template that this conversion step did not tag raises `UnsupportedQueryError` before it
is sent: with another psycopg minor, or one that converts it some other way.
"""

from __future__ import annotations

import functools
import inspect
import sys
import threading
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Self, TypeVar, cast
from weakref import WeakKeyDictionary

import psycopg
from psycopg import (
    AsyncConnection,
    AsyncCursor,
    AsyncServerCursor,
    BaseConnection,
    Connection,
    Cursor,
    ServerCursor,
    sql,
)
from psycopg.abc import Params, Query
from psycopg.rows import Row

from auditstream._model import Scope
from auditstream._scope import _current
from auditstream.errors import UnsupportedQueryError
from auditstream.transport import outgoing

if TYPE_CHECKING:
    from contextlib import _AsyncGeneratorContextManager, _GeneratorContextManager

    from psycopg._queries import PostgresQuery
    from psycopg.copy import AsyncCopy, AsyncWriter, Copy, Writer

__all__ = [
    "AsyncAuditConnection",
    "AsyncAuditCursorMixin",
    "AuditConnection",
    "AuditCursorMixin",
    "audited_cursor_class",
    "instrument",
]

AnyCursor = Cursor[Any] | AsyncCursor[Any]
AnyConnection = BaseConnection[Any]

# --- Query text -------------------------------------------------------------------------------

if sys.version_info >= (3, 14):
    from string.templatelib import Template

    def _is_template(query: object) -> bool:
        return isinstance(query, Template)
else:

    def _is_template(query: object) -> bool:
        return False


# The psycopg minors whose `_convert_query` step the template tests run against.
_TESTED_PSYCOPG = frozenset({(3, 3)})


def _hook_available() -> bool:
    """psycopg 3.3 turns a template into SQL text in `_convert_query(query, params)`. It is not
    public API: with another minor, or when it is missing or changed, a template inside a scope
    raises `UnsupportedQueryError` rather than going out untagged."""
    if sys.version_info < (3, 14):
        return False
    try:
        major, minor = (int(part) for part in psycopg.__version__.split(".")[:2])
    except ValueError:
        return False
    hook = getattr(Cursor, "_convert_query", None)
    if (major, minor) not in _TESTED_PSYCOPG or hook is None:
        return False
    return list(inspect.signature(hook).parameters) == ["self", "query", "params"]


_TEMPLATE_HOOK = _hook_available()


def _standard_conforming_strings(cur: AnyCursor) -> bool:
    return cur.connection.info.parameter_status("standard_conforming_strings") != "off"


# PostgreSQL's SJIS is Microsoft's code page 932, NEC and IBM extensions included, as psycopg2
# maps it. psycopg's `shift_jis` splits such a character (FA5C, 纊) into a lone byte and a
# backslash, which the lexer would read as an escape that PostgreSQL never sees (F-007).
_LEXING_CODECS = {"shift_jis": "cp932"}


def _codec(conn: AnyConnection) -> str:
    """The codec that reads the bytes sent on `conn` as PostgreSQL does."""
    encoding = conn.info.encoding
    return _LEXING_CODECS.get(encoding, encoding)


def _sql_text(cur: AnyCursor, query: Query, scope: Scope | None) -> tuple[Query, bool]:
    """The query to send and whether it may be prepared (step 2 and 3 of DESIGN 3.1)."""
    encoding = _codec(cur.connection)
    if isinstance(query, str):
        text = query
    elif isinstance(query, bytes):
        text = query.decode(encoding, "surrogateescape")
    elif isinstance(query, sql.Composable):
        text = query.as_bytes(cur).decode(encoding, "surrogateescape")
    else:
        raise TypeError(f"unsupported query type: {type(query).__name__}")
    out = outgoing(text, scope, standard_conforming_strings=_standard_conforming_strings(cur))
    if out.text == text:
        return query, out.may_prepare
    if isinstance(query, str):
        return out.text, out.may_prepare
    return out.text.encode(encoding, "surrogateescape"), out.may_prepare


# --- The no-prepare guard ---------------------------------------------------------------------

_guard_lock = threading.Lock()
_guards: WeakKeyDictionary[AnyConnection, tuple[int, int | None]] = WeakKeyDictionary()


def _hold(conn: AnyConnection) -> None:
    with _guard_lock:
        count, saved = _guards.get(conn, (0, conn.prepare_threshold))
        if count == 0:
            conn.prepare_threshold = None
        _guards[conn] = (count + 1, saved)


def _release(conn: AnyConnection) -> None:
    with _guard_lock:
        count, saved = _guards[conn]
        if count == 1:
            del _guards[conn]
            conn.prepare_threshold = saved
        else:
            _guards[conn] = (count - 1, saved)


@contextmanager
def _no_prepare(conn: AnyConnection) -> Iterator[None]:
    """No statement of `conn` is prepared meanwhile: psycopg's `executemany` asks for a prepared
    statement and only `prepare_threshold = None` stops it. Counted per connection, so the
    threshold comes back when the last holder leaves; another thread using the connection
    meanwhile only loses preparation, which is always safe."""
    _hold(conn)
    try:
        yield
    finally:
        _release(conn)


# --- Template strings -------------------------------------------------------------------------


class _Pending:
    """A template call in progress on `cursor`: its converted text is tagged for `scope`.
    `applied` records whether the conversion step ran `apply()`."""

    __slots__ = ("applied", "cursor", "held", "scope")

    def __init__(self, cursor: AnyCursor, scope: Scope | None) -> None:
        self.cursor = cursor
        self.scope = scope
        self.held = False
        self.applied = False

    def apply(self, pgq: PostgresQuery) -> None:
        encoding = _codec(self.cursor.connection)
        text = pgq.query.decode(encoding, "surrogateescape")
        scs = _standard_conforming_strings(self.cursor)
        out = outgoing(text, self.scope, standard_conforming_strings=scs)
        pgq.query = out.text.encode(encoding, "surrogateescape")
        self.applied = True
        if not out.may_prepare and not self.held:
            # The prepare decision follows the conversion inside the same psycopg call.
            _hold(self.cursor.connection)
            self.held = True


_pending: ContextVar[_Pending | None] = ContextVar("auditstream_pending_template", default=None)

_UNTAGGED = (
    "psycopg converted a template string query without the conversion step that tags it, so it "
    "was not sent; Auditstream supports templates with psycopg 3.3. Pass the query as str or "
    "sql.SQL"
)


class _Guarded(sql.Composable):
    """A template inside a scope, as psycopg receives it. Only the audited `_convert_query` of
    the pending call unwraps it; psycopg converting it any other way gets this error before
    anything is sent, never the template's text untagged."""

    def __init__(self, template: Query, pending: _Pending) -> None:
        super().__init__(template)
        self.pending = pending

    def as_bytes(self, context: Any = None) -> bytes:
        raise UnsupportedQueryError(_UNTAGGED)


def _require_hook(scope: Scope | None) -> None:
    if scope is not None and not _TEMPLATE_HOOK:
        raise UnsupportedQueryError(
            "a template string query needs psycopg 3.3 with its query conversion step, which "
            "this psycopg does not have; pass the query as str or sql.SQL"
        )


@contextmanager
def _template_call(
    cur: AnyCursor, query: Query, scope: Scope | None, *, sends: bool = True
) -> Iterator[Any]:
    """Yields the query to hand to psycopg. Inside a scope it is `_Guarded`; when psycopg
    returns from a call that `sends` a statement and the conversion step never ran, it raises
    too, rather than let that pass silently."""
    _require_hook(scope)
    if not _TEMPLATE_HOOK:
        yield query
        return
    pending = _Pending(cur, scope)
    token = _pending.set(pending)
    try:
        yield query if scope is None else _Guarded(query, pending)
    finally:
        _pending.reset(token)
        if pending.held:
            _release(cur.connection)
    if scope is not None and sends and not pending.applied:
        raise UnsupportedQueryError(_UNTAGGED)


def _unguard(pending: _Pending | None, value: Any) -> Any:
    if isinstance(value, _Guarded) and value.pending is pending:
        return value._obj
    return value


def _convert_hook(cur: AnyCursor, convert: Any, args: Any, kwargs: Any) -> PostgresQuery:
    """psycopg's conversion step, called with what psycopg passed, whatever its signature."""
    pending = _pending.get()
    if pending is None or pending.cursor is not cur:
        return cast("PostgresQuery", convert(*args, **kwargs))
    args = [_unguard(pending, arg) for arg in args]
    kwargs = {key: _unguard(pending, arg) for key, arg in kwargs.items()}
    pgq = cast("PostgresQuery", convert(*args, **kwargs))
    pending.apply(pgq)
    return pgq


def _template_copy_text(cur: AnyCursor, statement: Query, params: Params | None) -> bytes:
    """A template for `copy`, rendered client-side as psycopg's `copy` renders it."""
    if params is not None:
        raise TypeError("'copy()' with string template query doesn't support parameters")
    return sql.as_bytes(statement, cur)


# --- Cursors ----------------------------------------------------------------------------------


class AuditCursorMixin(Cursor[Row]):
    """Tags `execute`, `executemany`, `stream` and `copy` with the active scope. Combined with
    any `Cursor` subclass by `audited_cursor_class`."""

    __slots__ = ()

    def execute(
        self,
        query: Query,
        params: Params | None = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Self:
        scope = _current.get()
        run = cast(Any, super().execute)
        if _is_template(query):
            with _template_call(self, query, scope) as guarded:
                run(guarded, params, prepare=False if scope else prepare, binary=binary)
            return self
        text, may_prepare = _sql_text(self, query, scope)
        run(text, params, prepare=prepare if may_prepare else False, binary=binary)
        return self

    def executemany(
        self, query: Query, params_seq: Iterable[Params], *, returning: bool = False
    ) -> None:
        scope = _current.get()
        if _is_template(query):
            # An empty params_seq sends nothing: only an unguarded conversion raises.
            with _template_call(self, query, scope, sends=False) as guarded:
                return super().executemany(guarded, params_seq, returning=returning)
        text, may_prepare = _sql_text(self, query, scope)
        if may_prepare:
            return super().executemany(text, params_seq, returning=returning)
        with _no_prepare(self.connection):
            return super().executemany(text, params_seq, returning=returning)

    def stream(
        self,
        query: Query,
        params: Params | None = None,
        *,
        binary: bool | None = None,
        size: int = 1,
    ) -> Iterator[Row]:
        # Not a generator: the scope is read now, when the caller invokes stream.
        scope = _current.get()
        if _is_template(query):
            if scope is None:
                return super().stream(query, params, binary=binary, size=size)
            _require_hook(scope)
            return self._stream_template(query, params, scope, binary, size)
        text, _ = _sql_text(self, query, scope)
        return super().stream(text, params, binary=binary, size=size)

    def _stream_template(
        self, query: Query, params: Params | None, scope: Scope, binary: bool | None, size: int
    ) -> Iterator[Row]:
        with _template_call(self, query, scope) as guarded:
            rows = super().stream(guarded, params, binary=binary, size=size)
            first = next(rows, _END)  # psycopg sends the query on the first step
        if first is not _END:
            yield cast(Row, first)
            yield from rows

    def copy(
        self, statement: Query, params: Params | None = None, *, writer: Writer | None = None
    ) -> _GeneratorContextManager[Copy, None, None]:
        scope = _current.get()
        if _is_template(statement):
            if scope is None:
                return super().copy(statement, params, writer=writer)
            statement = _template_copy_text(self, statement, params)
        statement, _ = _sql_text(self, statement, scope)
        return super().copy(statement, params, writer=writer)

    if _TEMPLATE_HOOK:
        # Only for templates; forwarded as psycopg calls it, so that a change to this private
        # signature can break templates only.
        def _convert_query(self, *args: Any, **kwargs: Any) -> PostgresQuery:
            return _convert_hook(self, super()._convert_query, args, kwargs)


class AsyncAuditCursorMixin(AsyncCursor[Row]):
    """The async form of `AuditCursorMixin`."""

    __slots__ = ()

    async def execute(
        self,
        query: Query,
        params: Params | None = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Self:
        scope = _current.get()
        run = cast(Any, super().execute)
        if _is_template(query):
            with _template_call(self, query, scope) as guarded:
                await run(guarded, params, prepare=False if scope else prepare, binary=binary)
            return self
        text, may_prepare = _sql_text(self, query, scope)
        await run(text, params, prepare=prepare if may_prepare else False, binary=binary)
        return self

    async def executemany(
        self, query: Query, params_seq: Iterable[Params], *, returning: bool = False
    ) -> None:
        scope = _current.get()
        if _is_template(query):
            with _template_call(self, query, scope, sends=False) as guarded:
                return await super().executemany(guarded, params_seq, returning=returning)
        text, may_prepare = _sql_text(self, query, scope)
        if may_prepare:
            return await super().executemany(text, params_seq, returning=returning)
        with _no_prepare(self.connection):
            return await super().executemany(text, params_seq, returning=returning)

    def stream(
        self,
        query: Query,
        params: Params | None = None,
        *,
        binary: bool | None = None,
        size: int = 1,
    ) -> AsyncIterator[Row]:
        scope = _current.get()
        if _is_template(query):
            if scope is None:
                return super().stream(query, params, binary=binary, size=size)
            _require_hook(scope)
            return self._stream_template(query, params, scope, binary, size)
        text, _ = _sql_text(self, query, scope)
        return super().stream(text, params, binary=binary, size=size)

    async def _stream_template(
        self, query: Query, params: Params | None, scope: Scope, binary: bool | None, size: int
    ) -> AsyncIterator[Row]:
        with _template_call(self, query, scope) as guarded:
            rows = super().stream(guarded, params, binary=binary, size=size)
            first = await anext(rows, _END)
        if first is not _END:
            yield cast(Row, first)
            async for row in rows:
                yield row

    def copy(
        self, statement: Query, params: Params | None = None, *, writer: AsyncWriter | None = None
    ) -> _AsyncGeneratorContextManager[AsyncCopy, None]:
        scope = _current.get()
        if _is_template(statement):
            if scope is None:
                return super().copy(statement, params, writer=writer)
            statement = _template_copy_text(self, statement, params)
        statement, _ = _sql_text(self, statement, scope)
        return super().copy(statement, params, writer=writer)

    if _TEMPLATE_HOOK:
        # Only for templates; forwarded as psycopg calls it, so that a change to this private
        # signature can break templates only.
        def _convert_query(self, *args: Any, **kwargs: Any) -> PostgresQuery:
            return _convert_hook(self, super()._convert_query, args, kwargs)


_END: Any = object()

CursorT = TypeVar("CursorT", bound=Cursor[Any] | AsyncCursor[Any])


@functools.cache
def _audited(base: type[AnyCursor]) -> type[AnyCursor]:
    if issubclass(base, AuditCursorMixin | AsyncAuditCursorMixin):
        return base
    if issubclass(base, ServerCursor | AsyncServerCursor):
        raise TypeError(f"{base.__name__}: server-side cursors are not tagged (see the docs)")
    if issubclass(base, Cursor):
        mixin: type[AnyCursor] = AuditCursorMixin
    elif issubclass(base, AsyncCursor):
        mixin = AsyncAuditCursorMixin
    else:
        raise TypeError(f"{base.__name__} is not a psycopg Cursor or AsyncCursor class")
    if base in (Cursor, AsyncCursor):
        return mixin
    return type(f"Audit{base.__name__}", (base, mixin), {"__slots__": ()})


def audited_cursor_class(base: type[CursorT]) -> type[CursorT]:
    """The audited subclass of `base` (`Cursor`, `ClientCursor`, `RawCursor`, their async forms
    or a user's subclass), created once per class; an audited class is returned as it is. The
    audit mixin comes right above psycopg's own cursor in the MRO: the methods of a user's
    subclass run first, so a comment they append stays before the actor tag."""
    return cast(type[CursorT], _audited(cast(Any, base)))


# --- Connections ------------------------------------------------------------------------------


class AuditConnection(Connection[Row]):
    """A `Connection` whose cursors are audited, including any `cursor_factory` set later."""

    @property
    def cursor_factory(self) -> type[Cursor[Row]]:
        return self._audit_cursor_factory

    @cursor_factory.setter
    def cursor_factory(self, factory: type[Cursor[Row]]) -> None:
        self._audit_cursor_factory = audited_cursor_class(factory)


class AsyncAuditConnection(AsyncConnection[Row]):
    """An `AsyncConnection` whose cursors are audited, including any `cursor_factory` set later."""

    @property
    def cursor_factory(self) -> type[AsyncCursor[Row]]:
        return self._audit_cursor_factory

    @cursor_factory.setter
    def cursor_factory(self, factory: type[AsyncCursor[Row]]) -> None:
        self._audit_cursor_factory = audited_cursor_class(factory)


ConnT = TypeVar("ConnT", bound=Connection[Any] | AsyncConnection[Any])


def instrument(conn: ConnT) -> ConnT:
    """Audit the cursors of an existing connection and return it; idempotent. It works as the
    `configure` callback of a `ConnectionPool`. An `AsyncConnectionPool` awaits its callback:
    use `connection_class=AsyncAuditConnection` there. Not audited: a `cursor_factory` set on
    `conn` later, which a pool keeps for later borrowers (`connection_class=AuditConnection`
    audits it), and a cursor constructed directly (`ClientCursor(conn)`; use `conn.cursor()` or
    `audited_cursor_class(ClientCursor)(conn)`)."""
    if isinstance(conn, Connection | AsyncConnection):
        conn.cursor_factory = audited_cursor_class(conn.cursor_factory)
        return conn
    raise TypeError(f"{type(conn).__name__} is not a psycopg Connection or AsyncConnection")
