"""Python SDK for Auditstream, the audit trail engine for PostgreSQL.

The SDK tells PostgreSQL who made each change: it tags SQL statements with the actor of the
active scope, as defined by the Auditstream specification (``spec/transport.md``).

Only statements sent through ``auditstream.psycopg``, ``auditstream.psycopg2`` or an
instrumented SQLAlchemy engine carry the actor. asyncpg, pg8000 and connections that the SDK did
not create or instrument are not supported yet: inside a scope their statements go out
untagged, nothing raises, and their changes record a NULL actor. Text returned by
``auditstream.transport.tag_sql`` or ``retag_sql`` must be sent unprepared.
"""

from importlib.metadata import PackageNotFoundError, version

from auditstream import errors
from auditstream._model import (
    Actor,
    ActorType,
    Context,
    JSONValue,
    Principal,
    Scope,
    safe_request_id,
)
from auditstream._scope import SET_CONFIG_SQL, audit
from auditstream.errors import (
    AuditstreamError,
    InvalidActorError,
    InvalidContextError,
    NoActiveScopeError,
    PayloadTooLargeError,
    UnsupportedDriverError,
    UnsupportedQueryError,
)

try:
    __version__ = version("auditstream-sdk")
except PackageNotFoundError:  # pragma: no cover - only when running from a bare source tree
    __version__ = "0.0.0"

__all__ = [
    "SET_CONFIG_SQL",
    "Actor",
    "ActorType",
    "AuditstreamError",
    "Context",
    "InvalidActorError",
    "InvalidContextError",
    "JSONValue",
    "NoActiveScopeError",
    "PayloadTooLargeError",
    "Principal",
    "Scope",
    "UnsupportedDriverError",
    "UnsupportedQueryError",
    "__version__",
    "audit",
    "errors",
    "safe_request_id",
]
