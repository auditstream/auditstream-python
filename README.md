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

`audit.scope` is also an `async with` block and a decorator for plain and `async def` functions.
Work deferred past the block or the call (threads, callbacks, futures, lazy iterators) runs
outside the scope: wrap it with `audit.bind(fn)`, which runs `fn` under the scope active now, or
open a scope inside it. `audit.set_config_value()` is the parameter of `SET_CONFIG_SQL`, which
sets the actor for the current transaction only, ahead of the comment.

## License

[MIT](LICENSE)
