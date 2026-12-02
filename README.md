# Auditstream for Python

Python SDK for [Auditstream](https://auditstream.dev), the audit trail engine for PostgreSQL.

> **Status:** under development. Nothing is published to PyPI yet.

The SDK attributes every database write to the actor who made it. Inside an actor scope, each
SQL statement carries the actor as a trailing sqlcommenter comment, as the
[Auditstream specification](https://github.com/auditstream/auditstream/tree/main/spec) defines,
and the PostgreSQL triggers that `auditstream init` installs record it in the history.

## Scopes

```python
from auditstream import audit

with audit.scope({"type": "user", "id": "usr_42"}, context={"requestId": "req_1"}):
    ...  # statements sent here carry this actor; nested scopes replace it until they exit
```

`audit.scope` is also an `async with` block and a decorator. Work deferred past the block runs
outside the scope: wrap it with `audit.bind(fn)`. Inside a generator, open the scope around the
work only, never across a `yield`, or the consumer gets its actor. `audit.set_config_value()` is
the parameter of `SET_CONFIG_SQL`, which works only inside an explicit transaction and wins over
the comment. `SET LOCAL` with a literal is not offered: no actor JSON is ever quoted by hand.

## psycopg 3

```python
from auditstream.psycopg import AuditConnection, AsyncAuditConnection, instrument

conn = AuditConnection.connect(dsn)  # or instrument(psycopg.connect(dsn))
pool = ConnectionPool(dsn, connection_class=AuditConnection)  # or configure=instrument
apool = AsyncConnectionPool(dsn, connection_class=AsyncAuditConnection)
```

`execute`, `executemany`, `stream` and `copy` carry the actor of the scope active when they are
called. A statement that carries a tag is never prepared on the server, whatever
`prepare_threshold` is. On Python 3.14 with psycopg 3.3, template strings work as queries:
psycopg converts them as usual and the resulting text is tagged. Not tagged: server-side cursors
(`conn.cursor(name=...)`; use `SET_CONFIG_SQL` if functions they run write rows) and psycopg's
own `BEGIN`/`COMMIT`/`SAVEPOINT`, which write nothing. Behind PgBouncer before 1.21 or with
`max_prepared_statements = 0`, use `prepare_threshold=None`.

## License

[MIT](LICENSE)
