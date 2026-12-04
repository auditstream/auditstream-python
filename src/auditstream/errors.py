"""Errors raised by the Auditstream SDK.

Every error is an `AuditstreamError` with a stable `code`, and also derives from the built-in
exception that describes it best, so callers can catch either. Messages name fields, key paths
and limits; they never contain the actor's or the context's values.
"""

from __future__ import annotations

from typing import ClassVar, Literal

__all__ = [
    "AuditstreamError",
    "ErrorCode",
    "InvalidActorError",
    "InvalidContextError",
    "NoActiveScopeError",
    "PayloadTooLargeError",
    "UnsupportedDriverError",
    "UnsupportedQueryError",
]

ErrorCode = Literal[
    "INVALID_ACTOR",
    "INVALID_CONTEXT",
    "PAYLOAD_TOO_LARGE",
    "NO_ACTIVE_SCOPE",
    "UNSUPPORTED_QUERY",
    "UNSUPPORTED_DRIVER",
]


class AuditstreamError(Exception):
    """Base class of every error the SDK raises."""

    code: ClassVar[ErrorCode]


class InvalidActorError(AuditstreamError, ValueError):
    """The actor, its `onBehalfOf` principal or its `extra` breaks `spec/actor.md`."""

    code: ClassVar[ErrorCode] = "INVALID_ACTOR"


class InvalidContextError(AuditstreamError, ValueError):
    """The context or its `extra` breaks `spec/actor.md`."""

    code: ClassVar[ErrorCode] = "INVALID_CONTEXT"


class PayloadTooLargeError(AuditstreamError, ValueError):
    """The canonical JSON of the actor and its context is over 512 UTF-8 bytes."""

    code: ClassVar[ErrorCode] = "PAYLOAD_TOO_LARGE"


class NoActiveScopeError(AuditstreamError, LookupError):
    """An operation needs an active scope and there is none."""

    code: ClassVar[ErrorCode] = "NO_ACTIVE_SCOPE"


class UnsupportedQueryError(AuditstreamError, TypeError):
    """Inside a scope, a query that the driver cannot turn into SQL text to tag, or text that
    ends inside a string, quoted identifier or dollar quote that never closes."""

    code: ClassVar[ErrorCode] = "UNSUPPORTED_QUERY"


class UnsupportedDriverError(AuditstreamError, TypeError):
    """A database driver or dialect that the SDK does not instrument."""

    code: ClassVar[ErrorCode] = "UNSUPPORTED_DRIVER"
