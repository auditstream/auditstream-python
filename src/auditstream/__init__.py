"""Python SDK for Auditstream, the audit trail engine for PostgreSQL.

The SDK tells PostgreSQL who made each change: it tags SQL statements with the actor of the
active scope, as defined by the Auditstream specification (``spec/transport.md``).
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("auditstream")
except PackageNotFoundError:  # pragma: no cover - only when running from a bare source tree
    __version__ = "0.0.0"

__all__ = ["__version__"]
