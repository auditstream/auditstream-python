"""psycopg2 integration (DESIGN 3.1 and 3.3): every statement sent inside a scope carries the
scope's tag. psycopg2 never prepares a statement on the server, so there is nothing to disable.

Use `connect(dsn)`, `AuditConnection` as the `connection_factory`, or `instrument(conn)` an
existing connection::

    conn = auditstream.psycopg2.connect(dsn)
    pool = ThreadedConnectionPool(1, 4, dsn, connection_factory=AuditConnection)

The actor is read when `execute`, `executemany`, `callproc`, `copy_expert` or `copy_from` is
called, in the calling thread. Inside a scope, `execute` tags the text psycopg2 would send,
parameters included (`mogrify`), and sends that; `executemany` tags the query once; `callproc`
and `copy_from` are rebuilt as the text psycopg2 itself builds, then tagged. `extras.execute_batch`
and `execute_values` send one joined text through `execute`: it gets one tag at its end, which
every statement of it reads. Not tagged, as the spec asks an adapter to document: named
(server-side) cursors, `copy_to`, which only reads, the `BEGIN` and `COMMIT` psycopg2 sends
itself, and two cursors that bypass the audited factory. Writes made while one of these runs
record a NULL actor, even inside a scope: deferred constraint triggers and other writes fired at
`COMMIT`; the functions of a `WITH HOLD` named cursor, which write when the transaction of the
`DECLARE` commits, or at the `DECLARE` itself in autocommit; the functions of a named cursor,
which write at each `FETCH`. Inside an explicit transaction, `SET_CONFIG_SQL` sets the actor
for all of them, `COMMIT` included; in autocommit there is no transaction for it. The actor
holds until the transaction ends or another `SET_CONFIG_SQL` runs, nested scopes and other users
of the connection (threads sharing it) included; only a rollback to a savepoint opened before it
undoes it. A cursor
constructed directly (`extensions.cursor(conn)`): use `conn.cursor()` or
`audited_cursor_class(extensions.cursor)(conn)`. A `cursor_factory` set on a connection that
`instrument()` configured: a pool keeps that factory for later borrowers, so a pool takes
`connection_factory=AuditConnection`, which audits it. Template strings cannot run on
psycopg2: inside a scope they raise `UnsupportedQueryError`.
"""

from __future__ import annotations

import functools
import sys
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, TypeVar, cast

try:
    import psycopg2
    from psycopg2 import extensions, sql
except ImportError as error:
    raise ImportError(
        "auditstream.psycopg2 needs psycopg2: install psycopg2 or psycopg2-binary"
    ) from error

from auditstream._model import Scope
from auditstream._scope import _current
from auditstream.errors import UnsupportedQueryError
from auditstream.transport import outgoing

# The `copy_from` rebuild sends the text psycopg2 2.9 builds (the table name quoted); older
# versions send it unquoted, so the same call would behave differently inside a scope.
_VERSION: str = getattr(psycopg2, "__version__", "0")  # "2.9.10 (dt dec pq3 ext lo64)"
if tuple(int(part) for part in _VERSION.split(maxsplit=1)[0].split(".")[:2]) < (2, 9):
    raise ImportError(f"auditstream.psycopg2 needs psycopg2 2.9 or newer, not {_VERSION}")

if TYPE_CHECKING:
    from psycopg2._psycopg import _Vars
    from psycopg2.sql import Composable

    _SQLType = str | bytes | Composable

__all__ = ["AuditConnection", "AuditCursor", "audited_cursor_class", "connect", "instrument"]

if sys.version_info >= (3, 14):
    from string.templatelib import Template

    def _is_template(query: object) -> bool:
        return isinstance(query, Template)
else:

    def _is_template(query: object) -> bool:
        return False


def _check(query: object, scope: Scope | None) -> None:
    if scope is not None and _is_template(query):
        raise UnsupportedQueryError(
            "psycopg2 cannot run a template string query; use psycopg 3.3 or newer "
            "(auditstream.psycopg), or pass the query as str or sql.SQL"
        )


class AuditCursor(extensions.cursor):
    """A psycopg2 cursor that tags what it sends inside a scope. Combined with any cursor
    subclass (`DictCursor`, `RealDictCursor`, a user's) by `audited_cursor_class`."""

    def _codec(self) -> str:
        return extensions.encodings[self.connection.encoding]

    def _tag(self, text: bytes | str, scope: Scope) -> bytes | str | None:
        """`text` tagged for `scope` (same type), or None when it goes out unchanged."""
        decoded = text if isinstance(text, str) else text.decode(self._codec(), "surrogateescape")
        scs = self.connection.get_parameter_status("standard_conforming_strings") != "off"
        out = outgoing(decoded, scope, standard_conforming_strings=scs).text
        if out == decoded:
            return None
        return out if isinstance(text, str) else out.encode(self._codec(), "surrogateescape")

    def _text(self, query: _SQLType) -> bytes | str:
        return query.as_string(self) if isinstance(query, sql.Composable) else query

    def execute(self, query: _SQLType, vars: _Vars = None) -> None:
        scope = _current.get()
        _check(query, scope)
        if scope is None or self.name is not None:
            return super().execute(query, vars)
        return self._execute(query, vars, scope)

    def _execute(self, query: _SQLType, vars: _Vars, scope: Scope) -> None:
        # The text the server will receive, parameters merged as psycopg2 merges them: the tag
        # goes after whatever a parameter holds.
        tagged = self._tag(self.mogrify(query, vars), scope)
        if tagged is None:
            return super().execute(query, vars)
        return super().execute(tagged)

    def executemany(self, query: _SQLType, vars_list: Iterable[_Vars]) -> None:
        # The C loop does not call `execute`: the query is tagged once, before it.
        scope = _current.get()
        _check(query, scope)
        if scope is not None and self.name is None:
            query = self._tag(self._text(query), scope) or query
        return super().executemany(query, vars_list)

    def callproc(self, procname: str | bytes, parameters: _Vars = None) -> Any:
        scope = _current.get()
        if scope is None or self.name is not None:
            return super().callproc(procname, parameters)
        name = procname if isinstance(procname, str) else procname.decode(self._codec())
        values: list[Any]
        if isinstance(parameters, Mapping):
            # psycopg2: `SELECT * FROM f("a":=%s,"b":=%s)`, the values in the mapping's order.
            names = [extensions.quote_ident(key, self) for key in parameters]
            args = ",".join(f"{key}:=%s" for key in names)
            values = list(parameters.values())
        else:
            values = list(parameters or ())
            args = ",".join(["%s"] * len(values))
        self._execute(f"SELECT * FROM {name}({args})", values, scope)
        return None if isinstance(parameters, Mapping) else parameters  # as psycopg2 returns

    def copy_expert(self, sql: _SQLType, file: Any, size: int = 8192) -> None:
        scope = _current.get()
        _check(sql, scope)
        if scope is not None:
            sql = self._tag(self._text(sql), scope) or sql
        return super().copy_expert(sql, file, size)

    def copy_from(  # noqa: PLR0913, PLR0917 (psycopg2's signature)
        self,
        file: Any,
        table: str,
        sep: str = "\t",
        null: str = "\\N",
        size: int = 8192,
        columns: Iterable[str] | None = None,
    ) -> None:
        if _current.get() is None:
            return super().copy_from(file, table, sep, null, size, columns)
        # psycopg2 2.9 builds this text: identifiers quoted, the options as string literals.
        cols = ""
        if columns is not None:
            cols = "(" + ",".join(extensions.quote_ident(c, self) for c in columns) + ")"
        statement = (
            f"COPY {extensions.quote_ident(table, self)}{cols} FROM stdin"
            f" WITH DELIMITER AS {self._literal(sep)} NULL AS {self._literal(null)}"
        )
        return self.copy_expert(statement, file, size)

    def _literal(self, value: str) -> str:
        quoted = extensions.QuotedString(value)
        quoted.prepare(self.connection)
        return quoted.getquoted().decode(self._codec())


CursorT = TypeVar("CursorT", bound=extensions.cursor)


@functools.cache
def _audited(base: type[extensions.cursor]) -> type[extensions.cursor]:
    if issubclass(base, AuditCursor):
        return base
    if not issubclass(base, extensions.cursor):
        raise TypeError(f"{base.__name__} is not a psycopg2 cursor class")
    if base is extensions.cursor:
        return AuditCursor
    return type(f"Audit{base.__name__}", (base, AuditCursor), {})


def audited_cursor_class(base: type[CursorT]) -> type[CursorT]:
    """The audited subclass of the psycopg2 cursor class `base`, created once per class; an
    audited class is returned as it is. `AuditCursor` comes right above psycopg2's own cursor
    in the MRO: the methods of `base` run first, so a comment they append stays before the
    actor tag."""
    return cast(type[CursorT], _audited(cast(Any, base)))


def _picks_its_cursor(cls: type[extensions.connection], after: type | None = None) -> bool:
    """Whether a class of `cls`'s MRO (after `after`) overrides `cursor()`: psycopg2's
    `DictConnection`, `RealDictConnection`, `NamedTupleConnection` and `LoggingConnection` pick
    their own cursor class there when `cursor_factory` is None."""
    mro = cls.__mro__
    classes = mro[mro.index(after) + 1 :] if after is not None else mro
    return any("cursor" in vars(k) for k in classes if k is not extensions.connection)


_own_classes: dict[type[extensions.connection], type[extensions.cursor]] = {}


def _own_cursor_class(conn: extensions.connection, cursor: Any) -> type[extensions.cursor]:
    """The cursor class `cursor()` (the connection's method, unbound) creates by itself: read
    once per connection class from a probe cursor, which an unnamed cursor creates without a
    word to the server. psycopg2's connection classes pick it from their class alone."""
    own = _own_classes.get(type(conn))
    if own is None:
        probe = cursor(conn)
        probe.close()
        own = _own_classes[type(conn)] = type(probe)
    return own


class AuditConnection(extensions.connection):
    """A psycopg2 connection (a `connection_factory`) whose cursors are all audited, including
    those of a `cursor_factory` set later or passed to `cursor()`. As a base before one of
    psycopg2's own connection classes (what `connect(connection_factory=...)` builds), the
    cursor class that class picks is audited too."""

    def cursor(
        self,
        name: str | bytes | None = None,
        cursor_factory: Any = None,
        withhold: bool = False,
        scrollable: bool | None = None,
    ) -> Any:
        current: Any = self.cursor_factory  # None by default, which the stubs do not say
        factory = cursor_factory or current
        base: Any = super().cursor
        if factory is None:
            if _picks_its_cursor(type(self), AuditConnection):
                factory = _own_cursor_class(self, lambda _: base())  # no factory: its own
            else:
                factory = extensions.cursor
        # As a keyword: psycopg2's connection classes add their default with `setdefault`.
        return base(
            name,
            cursor_factory=audited_cursor_class(factory),
            withhold=withhold,
            scrollable=scrollable,
        )


@functools.cache
def _audited_connection(cls: type[extensions.connection]) -> type[extensions.connection]:
    if issubclass(cls, AuditConnection):
        return cls
    return type(f"Audit{cls.__name__}", (AuditConnection, cls), {})


ConnT = TypeVar("ConnT", bound=extensions.connection)


def instrument(conn: ConnT) -> ConnT:
    """Audit the cursors of an existing connection and return it; idempotent. The cursor class
    it uses now is wrapped, including the one a connection class such as `RealDictConnection`
    picks itself (`LoggingConnection`: after `initialize()`). Not audited: a `cursor_factory`
    set on `conn` later, which a pool keeps for later borrowers, or passed to `conn.cursor()`
    (`AuditConnection` audits those), and a cursor constructed directly
    (`extensions.cursor(conn)`; use `conn.cursor()` or
    `audited_cursor_class(extensions.cursor)(conn)`)."""
    if not isinstance(conn, extensions.connection):
        raise TypeError(f"{type(conn).__name__} is not a psycopg2 connection")
    if isinstance(conn, AuditConnection):
        return conn
    current: Any = conn.cursor_factory
    if current is None:
        if _picks_its_cursor(type(conn)):
            current = _own_cursor_class(conn, type(conn).cursor)
        else:
            current = extensions.cursor
    conn.cursor_factory = audited_cursor_class(current)
    return conn


def connect(
    dsn: str | None = None,
    connection_factory: Any = None,
    cursor_factory: Any = None,
    **kwargs: Any,
) -> extensions.connection:
    """`psycopg2.connect(...)`, with psycopg2's signature, and `AuditConnection` as the
    `connection_factory`. A connection class of your own, by position or by keyword, is combined
    with it (`AuditConnection` first), so the cursor class your class picks is audited; any other
    factory callable is instrumented."""
    factory = connection_factory or AuditConnection
    if isinstance(factory, type) and issubclass(factory, extensions.connection):
        factory = _audited_connection(cast(Any, factory))
    conn: extensions.connection = psycopg2.connect(
        dsn, connection_factory=factory, cursor_factory=cursor_factory, **kwargs
    )
    return instrument(conn)
