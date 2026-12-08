# SQLAlchemy

`auditstream.sqlalchemy` audits a SQLAlchemy 2.0 or 2.1 engine: every statement the engine sends
inside an actor scope carries the scope's actor in a trailing comment, and the triggers that
`auditstream init` installs record it. ORM and Core, transactions, savepoints, `executemany` and
bulk operations are covered. A runnable example is in
[`examples/sqlalchemy/`](../examples/sqlalchemy/).

## Install

```sh
pip install "auditstream-sdk[sqlalchemy,psycopg]"   # psycopg 3
pip install "auditstream-sdk[sqlalchemy]" psycopg2-binary   # or psycopg2 2.9 or newer
```

Synchronous engines on `postgresql+psycopg` and `postgresql+psycopg2` are supported. Other
dialects (asyncpg, pg8000) and async engines raise `UnsupportedDriverError`.

## Instrument the engine

```python
from sqlalchemy import create_engine

from auditstream import audit
from auditstream.sqlalchemy import instrument_engine

engine = instrument_engine(create_engine("postgresql+psycopg://app_user@localhost/app"))
```

`instrument_engine` returns the engine and may be called more than once. It sets the audited
cursor class on each DBAPI connection of the pool, including connections opened before the call
(at their next checkout). Checking a connection out never reads an actor: the actor is read when
SQLAlchemy calls `execute` or `executemany`, in the calling thread.

## Scopes and the ORM

```python
with Session(engine) as session:
    with audit.scope({"type": "user", "id": "usr_42"}), session.begin():
        session.add(Invoice(status="draft"))
```

The ORM writes when the session flushes, so a write is attributed to the scope active at the
flush, not when the attribute was set. Flush or commit inside the scope: in the block above,
`session.begin()` commits as it exits, before the scope does. A flush outside any scope records
a `NULL` actor.

Core, `text()`, `exec_driver_sql()` and `engine.raw_connection()` work the same way. Every
statement carries the scope active when it runs, so one transaction may hold writes of several
actors, and `SAVEPOINT`, `begin_nested()` and their rollbacks need nothing more. A nested
`audit.scope` replaces the outer actor until it exits.

`executemany`, insertmanyvalues (multi-row `INSERT … RETURNING`), `bulk_save_objects`,
`bulk_update_mappings` and ORM bulk `insert(Model)` / `update(Model)` carry the actor of the
call that sends them. With psycopg2, `executemany_mode="values_plus_batch"` sends one tagged
statement per page. Statements from different threads are never batched together.

## Threads and pools

Work that runs after the scope it came from, or in another thread, gets the scope current where
it runs, not the one it was created under. Three cases need care.

Executor work needs `audit.bind`. A thread runs under the `contextvars` context it started in.
By default that context is empty, with no scope. With Python 3.14 `thread_inherit_context` (the
default of free-threaded builds; `-X thread_inherit_context=1` or
`PYTHON_THREAD_INHERIT_CONTEXT=1` elsewhere), a new thread starts in a copy of the context of
the code that started it, and keeps it for its whole life: a `ThreadPoolExecutor`, or asyncio's
default executor (`loop.run_in_executor(None, ...)`), whose worker thread started in alice's
request runs every later unbound job as alice, whichever request submitted it.
`executor.submit(audit.bind(fn))` runs `fn` under the scope active when `bind` is called, or
under no scope if none was, whatever the worker inherited. `asyncio.to_thread` copies the
caller's context and needs nothing more. Threads sharing one pooled engine each keep their own
actor: a connection carries no actor from one checkout to the next.

Generator cleanup runs under the scope current where the generator is closed or collected. A
generator whose `finally` writes, dropped in alice's request and collected during bob's, writes
as bob; asyncio finalizes an abandoned async generator in the context current when it is
collected. Close such generators inside the scope: `contextlib.closing` or
`contextlib.aclosing`.

Open a psycopg pool (`psycopg_pool`) at startup, outside any scope. `AsyncConnectionPool.open()`
starts its worker tasks in the current context, and `ConnectionPool` its worker threads, which
inherit that context with `thread_inherit_context`. Every connection the pool opens later runs
its `configure` callback there: a pool opened lazily inside a request runs `configure` as that
request's actor for the life of the pool.

## Existing tags

Inside a scope, a statement that already carries an `auditstream` tag for another actor gets the
scope's tag instead; other sqlcommenter pairs stay. Outside a scope, an existing tag is kept
(`spec/transport.md`, "Statements that already carry a tag").

## Prepared statements and PgBouncer

A statement that carries a tag is never prepared on the server. With psycopg 3 it runs with
`prepare=False` whatever `prepare_threshold` is. Its text still fills psycopg's prepare
counters, which keep `prepared_max` texts (100 by default), and each actor gives another text: with
many actors the counts of untagged statements are pushed out, and those are prepared later or
never. If that matters, raise `dbapi_connection.prepared_max` in a `connect` event listener; it
also bounds how many untagged statements stay prepared on the server (more server memory; behind
PgBouncer, see `max_prepared_statements`).
psycopg2 never prepares statements on the server.

The comment transport keeps no session state, so it works through PgBouncer in transaction mode.
Behind PgBouncer older than 1.21 or with `max_prepared_statements = 0`, untagged statements that
psycopg 3 prepares fail with or without Auditstream: turn preparing off there with
`create_engine(url, connect_args={"prepare_threshold": None})`.

## Not tagged

- `stream_results=True` and `yield_per` on psycopg 3 or psycopg2 use server-side (named)
  cursors, which are not tagged. Functions they call write at each `FETCH`, with a NULL actor.
- The driver's own `BEGIN` and `COMMIT`. Deferred constraint triggers and any other write fired
  at commit run during that `COMMIT` (`session.commit()`, `engine.begin()` leaving its block,
  the commit at the end of a Flask request), with a NULL actor even inside a scope.
- `WITH HOLD` cursors of the driver (on `engine.raw_connection()`): their functions write when
  the transaction commits, or at the `DECLARE` on an autocommit connection, before any `FETCH`.

`SET_CONFIG_SQL` sets the actor for the rest of an explicit transaction, its `COMMIT` included,
and wins over the comment, so it covers all of these inside a transaction. The actor holds
until the transaction ends or another `SET_CONFIG_SQL` runs, nested scopes and other users of
the connection included; only a rollback to a savepoint opened before it (a `begin_nested()`
entered before it) undoes it.
It does nothing on an autocommit connection (`isolation_level="AUTOCOMMIT"`), where there is
no transaction for it. Use it only inside a transaction:

```python
from auditstream import SET_CONFIG_SQL

with audit.scope({"type": "user", "id": "usr_42"}), engine.begin() as conn:
    conn.exec_driver_sql(SET_CONFIG_SQL, (audit.set_config_value(),))
```

A write-only mode that sends `set_config` lazily before each transaction's first write is not
offered; `SET LOCAL` with a literal is not offered either, so no actor JSON is ever quoted by
hand.
