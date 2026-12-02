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

## License

[MIT](LICENSE)
