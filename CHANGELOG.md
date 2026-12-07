# Changelog

Notable changes to the `auditstream-sdk` package, imported as `auditstream`. It follows
[Semantic Versioning](https://semver.org/): until 1.0, a minor version may change the API.

## 0.1.0

The first release. The distribution is `auditstream-sdk`: PyPI does not accept `auditstream`,
too close to the unrelated `audit-stream`. The import is `auditstream`. It targets the
[Auditstream specification 0.2.1](https://github.com/auditstream/auditstream/tree/spec-v0.2.1/spec)
and passes its conformance suite, active-scope cases included.

- Actor scopes on `contextvars`: `audit.scope` as a `with` block, an `async with` block and a
  decorator, and `audit.bind` for work deferred past the block.
- The trailing-comment transport: `tag_sql()` and `retag_sql()`. Inside a scope the scope's tag
  replaces any existing tag, and text that ends inside an open quote raises
  `UnsupportedQueryError`.
- psycopg 3 (extra `psycopg`): `AuditConnection`, `AsyncAuditConnection` and `instrument()`. A
  statement that carries a tag is never prepared on the server.
- psycopg2 2.9 or newer: `connect()`, `AuditConnection` and `instrument()`.
- SQLAlchemy 2.0 and 2.1 synchronous engines on psycopg 3 or psycopg2 (extra `sqlalchemy`):
  `instrument_engine()`.
- Flask with Flask-SQLAlchemy and Flask-Migrate (extra `flask`): the `Auditstream` extension.
- `SET_CONFIG_SQL` and `audit.set_config_value()` for writes that carry no tag.
- Python 3.11 to 3.14, PostgreSQL 15 to 19, directly and through PgBouncer in transaction mode.
