# Auditstream for Python

Python SDK for [Auditstream](https://auditstream.dev), the audit trail engine for PostgreSQL.

> **Status:** 0.1, the first release. Until 1.0 the API may change between minor versions.
> asyncpg, FastAPI and Django are planned; see the
> [roadmap](https://auditstream.dev/docs/roadmap/#v04-python-sdk-and-siem-export).

The SDK attributes every database write to the actor who made it. Inside an actor scope, each
SQL statement carries the actor as a trailing sqlcommenter comment, as the
[Auditstream specification](https://github.com/auditstream/auditstream/tree/main/spec) defines,
and the PostgreSQL triggers that `auditstream init` installs record it in the history.

Targets the [Auditstream specification 0.2.1](https://github.com/auditstream/auditstream/tree/spec-v0.2.1/spec)
(`spec-v0.2.1`). Python 3.11 to 3.14, PostgreSQL 15 to 19, directly or through PgBouncer in
transaction mode.

## Quick start

1. Install the [`auditstream` CLI](https://auditstream.dev/docs/getting-started/) and generate
   the capture migration. It connects with `--database-url` (or `DATABASE_URL`) as a role that
   can install it; `--app-role` names the role your application connects as, which may then read
   the history. Apply the file it writes in `migrations/` on a direct (not pooled) PostgreSQL
   connection, with your migration tool or `psql`.

   ```sh
   auditstream --database-url "$ADMIN_DATABASE_URL" init --migrations sql \
     --table public.invoice --app-role app_user
   ```

2. Install the SDK with the extra of your driver. The core has no dependencies. The package is
   `auditstream-sdk` on PyPI and `auditstream` in Python.

   ```sh
   pip install "auditstream-sdk[psycopg]"
   ```

3. Run your writes inside an actor scope:

   ```python
   from auditstream import audit
   from auditstream.psycopg import AuditConnection

   dsn = "postgresql://app_user@localhost/app"
   with AuditConnection.connect(dsn) as conn:
       with audit.scope({"type": "user", "id": "usr_42"}):
           conn.execute("UPDATE invoice SET status = %s WHERE id = %s", ("paid", 1))
   ```

   PostgreSQL receives the statement with the actor in a trailing comment, never as a prepared
   statement:

   ```sql
   UPDATE invoice SET status = $1 WHERE id = $2 /*auditstream='eyJ0eXBlIjoidXNlciIsImlkIjoidXNyXzQyIn0'*/
   ```

4. Read who made the change: `SELECT actor, actor_source FROM auditstream.changes` gives
   `{"id": "usr_42", "type": "user"}` and `comment`.

A trailing comment is an assertion by the application, not authentication: the scope is set by
your code from an identity it has already checked.

## What is tagged

Only statements sent through `auditstream.psycopg`, `auditstream.psycopg2` or an instrumented
SQLAlchemy engine carry the actor. asyncpg, pg8000 and connections that the SDK did not create
or instrument are not supported yet: inside a scope their statements go out untagged, nothing
raises, and their changes record a NULL actor.

`auditstream.transport.tag_sql(sql)` and `retag_sql(sql, scope)` return a statement text with the
tag, for text you send yourself. Send it unprepared: through an `AuditConnection` or an
instrumented connection, which never prepares text that carries a tag, or on a psycopg 3
connection with `prepare_threshold=None`. `prepare=False` covers `execute` only: psycopg 3's
`executemany` prepares past `prepare_threshold`. A driver that prepares it, such as asyncpg's
statement cache, keeps the actor in a named prepared statement on the server, which the
specification forbids.

Inside a scope, text that ends inside a string, quoted identifier or dollar quote that never
closes raises `UnsupportedQueryError` and is not sent: PostgreSQL rejects it outside a scope,
and a tag appended to it could close the string and make it run.

## Scopes

```python
from auditstream import audit

with audit.scope({"type": "user", "id": "usr_42"}, context={"requestId": "req_1"}):
    ...  # statements sent here through an audited connection carry this actor;
    # nested scopes replace it until they exit, unless SET_CONFIG_SQL ran in the transaction
```

`audit.scope` is also an `async with` block and a decorator. Work deferred past the block runs
under the scope current where it runs, not the block's: wrap it with `audit.bind(fn)`. Submit
executor work as `audit.bind(fn)`: with Python 3.14 `thread_inherit_context` (the default of
free-threaded builds), a worker thread keeps the scope current when it started and runs unbound
work of later requests as that actor. Generator cleanup runs under the scope current where the
generator is closed or collected: close it inside the scope (`contextlib.closing`). Open a
psycopg pool at startup, outside any scope: its workers keep the context they started in. See
[Threads and pools](docs/sqlalchemy.md#threads-and-pools). Inside a generator, open the scope
around the work only, never across a `yield`, or the consumer gets its actor.
`audit.set_config_value()` is the parameter of `SET_CONFIG_SQL`, which works only inside an
explicit transaction and wins over the comment: the actor holds until the transaction ends or
another `SET_CONFIG_SQL` runs, nested scopes and other users of the connection (threads or
asyncio tasks sharing it, with either driver) included; only a rollback to a savepoint opened
before it undoes it. `SET LOCAL` with a literal is not offered: no
actor JSON is ever quoted by hand.

### Numbers in unknown keys

Keys of the actor, `onBehalfOf` or context other than the known ones go in `extra`, and any key
in a payload that is not known becomes `extra` too. A number there, at any depth, must be an
integer from `-(2**53 - 1)` to `2**53 - 1` (`-9007199254740991` to `9007199254740991`). A
`float` with no fraction counts as that integer (`1.0` is written `1`). A fraction (`0.93`),
NaN, an infinity, a larger integer and any other numeric type (`Decimal`, `Fraction`, NumPy
scalars) raise `InvalidActorError`, or `InvalidContextError` in the context. So both SDKs write
the same bytes for the same actor. This is stricter than `spec/transport.md`, which permits any
JSON value in an unknown key and which the TypeScript SDK follows: send a fraction or a 64-bit
identifier as a string (`"0.93"`, `"9007199254740993"`). `true` and `false` are not numbers and
stay as they are. Unknown keys are written after the known ones, sorted by UTF-16 code units,
and the keys of nested objects too, so equal actors always get the same tag.

`__proto__`, `constructor` and `prototype` are valid keys, in `extra` and in nested objects, as
`spec/actor.md` allows any key without NUL. But the TypeScript SDK refuses them, at any depth,
to guard JavaScript objects against prototype pollution: it does not encode them and reads a tag
holding one as invalid. So a TypeScript service cannot read a tag that Python wrote with one of
these keys; avoid them where both SDKs read the same tags.

The canonical JSON of the actor and its context must fit in 512 UTF-8 bytes. An actor,
`onBehalfOf` or context that cannot fit on its own (a string over 510 characters, a value nested
too deep to fit, an object with too many keys) raises `PayloadTooLargeError` as soon as
it is built, before it is copied or serialized; `Scope.build` checks the whole payload.

`Actor`, `Principal`, `Context` and `Scope` are immutable, and `extra` is a read-only `dict`
holding copies of what was given. They survive `copy.deepcopy` and `pickle`; a pickled `Scope` is
built and validated again when loaded. `dataclasses.asdict` gives plain, mutable `dict` values.

### What the tag reveals

The actor and its context travel in the SQL text, base64url-encoded, not encrypted. Whoever can
read statement text decodes them: `pg_stat_activity` (any role with `pg_read_all_stats`), the
PostgreSQL server logs (`log_statement`, `log_min_duration_statement`, `auto_explain`, and the
`STATEMENT:` line after an error), `pg_stat_statements`, which keeps the first text of a
normalized statement and shows it for every later execution by any actor, and PgBouncer logs.
`SET_CONFIG_SQL` puts the same JSON in the logged parameters. So, as `spec/actor.md` asks, an
actor carries opaque identifiers only: `usr_42`, never an email address or a name, in `id`,
`tenant` and `extra` alike. `ip` and `userAgent` (`Context.ip`, `Context.user_agent`) are
opt-in: the SDK never fills them; set them only where that exposure is accepted. `repr()` of an
`Actor`, `Context` or `Scope` shows which fields are set, not their values.

## psycopg 3

Here `dsn` is the connection string; the pools need the `psycopg-pool` package.

```python
import psycopg
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from auditstream.psycopg import AuditConnection, AsyncAuditConnection, instrument

conn = AuditConnection.connect(dsn)  # or instrument(psycopg.connect(dsn))
pool = ConnectionPool(dsn, connection_class=AuditConnection, open=True)
apool = AsyncConnectionPool(dsn, connection_class=AsyncAuditConnection, open=False)
# at startup, in the event loop and outside any scope: await apool.open()
```

`execute`, `executemany`, `stream` and `copy` carry the actor of the scope active when they are
called. A statement that carries a tag is never prepared on the server, whatever
`prepare_threshold` is, but its text still fills psycopg's prepare counters, which keep
`prepared_max` texts (100 by default). Each actor gives another text, so with many actors the
counts of untagged statements are pushed out, and those are prepared later or never: raise
`prepared_max` if that matters, knowing that it also bounds how many untagged statements stay
prepared on the server (more server memory; behind PgBouncer, see `max_prepared_statements`). On Python 3.14 with psycopg 3.3, template strings work as queries:
psycopg converts them as usual and the resulting text is tagged. With another psycopg version,
a template inside a scope raises `UnsupportedQueryError` before it is sent. Not tagged: server-side cursors
(`conn.cursor(name=...)`) and psycopg's own `BEGIN`/`COMMIT`/`SAVEPOINT`; see
[Writes that carry no tag](#writes-that-carry-no-tag) for the writes they make. Behind PgBouncer
before 1.21 or with `max_prepared_statements = 0`, use `prepare_threshold=None`.

Two cursors bypass the audited factory and are not tagged either. A cursor constructed directly,
`ClientCursor(conn)` or `AsyncClientCursor(conn)`: use `conn.cursor()` (set `conn.cursor_factory`)
or `audited_cursor_class(ClientCursor)(conn)`. A `cursor_factory` set on a connection that
`instrument()` configured: a pool keeps that factory for later borrowers, so give a pool
`connection_class=AuditConnection`, whose setter audits any factory, rather than
`configure=instrument`.

## psycopg2

Install `psycopg2` or `psycopg2-binary` 2.9 or newer yourself; there is no extra for it.

```python
from psycopg2.pool import ThreadedConnectionPool

import auditstream.psycopg2
from auditstream.psycopg2 import AuditConnection

conn = auditstream.psycopg2.connect(dsn)
pool = ThreadedConnectionPool(1, 4, dsn, connection_factory=AuditConnection)
```

`execute`, `executemany`, `callproc`, `copy_expert` and `copy_from` carry the actor of the scope
active when they are called; `extras.execute_batch` and `execute_values` too, one tag per page.
psycopg2 never prepares statements on the server. Template strings cannot run on psycopg2:
inside a scope they raise `UnsupportedQueryError`. Not tagged: named cursors
(`conn.cursor(name=...)`), `copy_to`, and psycopg2's own `BEGIN`/`COMMIT`; see
[Writes that carry no tag](#writes-that-carry-no-tag) for the writes they make.
`instrument(conn)` audits an existing connection's current cursor class only: a
`cursor_factory` set on it later, which a pool keeps for later borrowers, or passed to
`conn.cursor()`, is not audited. Prefer `connect()` or `AuditConnection`, which audit those too.
A cursor constructed directly, `extensions.cursor(conn)`, is not tagged: use `conn.cursor()` or
`audited_cursor_class(extensions.cursor)(conn)`.

On both drivers a cursor class of your own (`cursor_factory`) is audited by placing the SDK right
above the driver's own cursor: your methods run first, so a comment they append to the query (a
tracing commenter such as sqlcommenter) comes before the actor tag, which stays the final comment.

## Writes that carry no tag

A change records the actor of the statement the server is running when the row changes. These
writes happen while it runs a statement that carries no tag, so they record a NULL actor even
inside a scope:

- Deferred constraint triggers and any other write fired at commit: they run during the
  driver's own `COMMIT`, which is not tagged. This includes SQLAlchemy's `session.commit()` and
  the commit at the end of a Flask request.
- `WITH HOLD` cursors (`conn.cursor(name=..., withhold=True)`): the functions they run write
  when the transaction of the `DECLARE` commits, before any `FETCH`. On an autocommit connection
  that is the `DECLARE` itself.
- Server-side cursors (`conn.cursor(name=...)`, SQLAlchemy `stream_results=True` and
  `yield_per`): the functions they run write at each `FETCH`.

Inside an explicit transaction, `SET_CONFIG_SQL` with `audit.set_config_value()` sets the actor
for the rest of the transaction, its `COMMIT` included, and covers all three. The actor holds
until the transaction ends or another `SET_CONFIG_SQL` runs, nested scopes and other users of
the connection included; only a rollback to a savepoint opened before it undoes it. An autocommit
connection has no transaction for it: run `SET_CONFIG_SQL` there and a `WITH HOLD` cursor still
records NULL, so declare such a cursor inside an explicit transaction.

## SQLAlchemy

```python
from auditstream.sqlalchemy import instrument_engine

engine = instrument_engine(create_engine("postgresql+psycopg://app_user@localhost/app"))
```

Synchronous engines on psycopg 3 or psycopg2 (`pip install "auditstream-sdk[sqlalchemy]"`): ORM
flushes, Core, savepoints and bulk operations carry the actor of the scope active when they run,
so flush or commit inside the scope. See [docs/sqlalchemy.md](docs/sqlalchemy.md) and the
runnable [example](examples/sqlalchemy/).

## Flask

```python
from auditstream.flask import Auditstream

db.init_app(app)
Auditstream(app, actor=lambda request: {"type": "user", "id": ...}, required=True, sqlalchemy=db)
```

`pip install "auditstream-sdk[flask]"`: each request runs with the actor the resolver returns, up to
the end of its response, under the Werkzeug server and gunicorn `sync`, `gthread` and `gevent`
workers, and in async views. `required=True` answers 401 without an actor. See
[docs/flask.md](docs/flask.md) and the runnable [example](examples/flask/).

## License

[MIT](LICENSE)
