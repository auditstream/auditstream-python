"""F-073: a zero at exponent 1073741823, which PostgreSQL 16 to 19 accept in `jsonb`."""

from __future__ import annotations

import base64

import pytest

from auditstream.transport import decode_sql


def number(value: str) -> str:
    text = '{"type":"user","id":"u","n":' + value + "}"
    raw = base64.urlsafe_b64encode(text.encode("utf-8")).rstrip(b"=").decode("ascii")
    return f"SELECT 1 /*auditstream='{raw}'*/"


@pytest.mark.parametrize(
    "value", ["0e1073741823", "0.0e1073741823", "-0E1073741823", "0e+1073741823"]
)
def test_decode_accepts_a_zero_at_the_exponent_limit(value: str) -> None:
    decoded = decode_sql(number(value))
    assert decoded.actor_source == "comment"
    assert decoded.actor is not None
    assert decoded.actor["n"] == 0


@pytest.mark.parametrize(
    "value",
    [
        "0e1073741824",  # past the limit
        "0e-1073741824",
        "0e-1073741823",  # at the limit, but 1,073,741,823 digits after the point
        "1e1073741823",  # at the limit, but too many digits before the point
        "1e-1073741823",
    ],
)
def test_decode_rejects_the_numbers_around_it(value: str) -> None:
    assert decode_sql(number(value)).actor_source == "invalid"
