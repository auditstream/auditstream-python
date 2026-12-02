"""The error hierarchy: codes, built-in bases, and the names of `auditstream.errors`."""

from __future__ import annotations

import pytest

from auditstream import errors
from auditstream.errors import (
    AuditstreamError,
    InvalidActorError,
    InvalidContextError,
    NoActiveScopeError,
    PayloadTooLargeError,
    UnsupportedDriverError,
    UnsupportedQueryError,
)


@pytest.mark.parametrize(
    ("error", "code", "builtin"),
    [
        (InvalidActorError, "INVALID_ACTOR", ValueError),
        (InvalidContextError, "INVALID_CONTEXT", ValueError),
        (PayloadTooLargeError, "PAYLOAD_TOO_LARGE", ValueError),
        (NoActiveScopeError, "NO_ACTIVE_SCOPE", LookupError),
        (UnsupportedQueryError, "UNSUPPORTED_QUERY", TypeError),
        (UnsupportedDriverError, "UNSUPPORTED_DRIVER", TypeError),
    ],
)
def test_error_classes(error: type[AuditstreamError], code: str, builtin: type[Exception]) -> None:
    assert issubclass(error, AuditstreamError)
    assert issubclass(error, builtin)
    assert error.code == code
    raised = error("message")
    assert raised.code == code
    assert str(raised) == "message"
    assert getattr(errors, error.__name__) is error


def test_every_error_class_is_exported() -> None:
    classes = {
        name
        for name, value in vars(errors).items()
        if isinstance(value, type) and issubclass(value, AuditstreamError)
    }
    assert set(errors.__all__) == classes | {"ErrorCode"}
