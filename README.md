# Auditstream for Python

Python SDK for [Auditstream](https://auditstream.dev), the audit trail engine for PostgreSQL.

> **Status:** under development. Nothing is published to PyPI yet.

The SDK attributes every database write to the actor who made it. Inside an actor scope, each
SQL statement carries the actor as a trailing sqlcommenter comment, as the
[Auditstream specification](https://github.com/auditstream/auditstream/tree/main/spec) defines,
and the PostgreSQL triggers that `auditstream init` installs record it in the history.

## License

[MIT](LICENSE)
