"""The numbers rule of DESIGN 1.2: `scope.json` spells every number as `JSON.stringify` does.

The expected bytes are what the TypeScript SDK writes for the same payload. An integral float is
written as an integer; a non-integral float, NaN, an infinity, an integer outside ±(2**53 - 1)
and any other numeric type are rejected, with an error that names the key path, never the value.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest

from auditstream import (
    Actor,
    Context,
    InvalidActorError,
    InvalidContextError,
    JSONValue,
    Principal,
    Scope,
)

MAX = 2**53 - 1

# How a number reaches the payload, and where it is then written.
Placement = Callable[[Any], Scope]


def in_actor(value: Any) -> Scope:
    return Scope.build(Actor.user("u", extra={"n": value}))


def in_list(value: Any) -> Scope:
    return Scope.build(Actor.user("u", extra={"n": [0, value]}))


def in_object(value: Any) -> Scope:
    return Scope.build(Actor.user("u", extra={"n": {"m": value}}))


def in_on_behalf_of(value: Any) -> Scope:
    principal = Principal("user", "p", extra={"n": value})
    return Scope.build(Actor.ai_agent("a", on_behalf_of=principal))


def in_context(value: Any) -> Scope:
    return Scope.build(Actor.user("u"), Context(extra={"n": value}))


def in_payload(value: Any) -> Scope:
    return Scope.from_payload({"type": "user", "id": "u", "n": value})


PLACEMENTS: dict[str, tuple[Placement, str, str]] = {
    # name: (placement, JSON around the number, error path)
    "actor": (in_actor, '{"type":"user","id":"u","n":%s}', "actor.extra['n']"),
    "list": (in_list, '{"type":"user","id":"u","n":[0,%s]}', "actor.extra['n'][1]"),
    "object": (in_object, '{"type":"user","id":"u","n":{"m":%s}}', "actor.extra['n']['m']"),
    "onBehalfOf": (
        in_on_behalf_of,
        '{"type":"ai_agent","id":"a","onBehalfOf":{"type":"user","id":"p","n":%s}}',
        "actor.onBehalfOf.extra['n']",
    ),
    "context": (
        in_context,
        '{"type":"user","id":"u","context":{"n":%s}}',
        "context.extra['n']",
    ),
    "payload": (in_payload, '{"type":"user","id":"u","n":%s}', "actor.extra['n']"),
}

ACCEPTED: list[tuple[str, Any, str]] = [
    ("integral-float", 1.0, "1"),
    ("negative-zero", -0.0, "0"),
    ("negative-integral-float", -42.0, "-42"),
    ("int", 7, "7"),
    ("zero", 0, "0"),
    ("max-safe", MAX, "9007199254740991"),
    ("min-safe", -MAX, "-9007199254740991"),
    ("max-safe-float", float(MAX), "9007199254740991"),
    ("true", True, "true"),
    ("false", False, "false"),
]

REJECTED: list[tuple[str, Any, str]] = [
    ("two-to-the-53", 2**53, "must lie within"),
    ("minus-two-to-the-53", -(2**53), "must lie within"),
    ("two-to-the-53-float", float(2**53), "must lie within"),
    ("1e16", 1e16, "must lie within"),
    ("fraction-float", 1.5, "must be an integral number"),
    ("nan", float("nan"), "must be a finite number"),
    ("inf", float("inf"), "must be a finite number"),
    ("minus-inf", float("-inf"), "must be a finite number"),
    ("decimal", Decimal("1"), "must be an int or a float, not Decimal"),
    ("fraction", Fraction(1, 1), "must be an int or a float, not Fraction"),
]


@pytest.mark.parametrize("where", PLACEMENTS)
@pytest.mark.parametrize(("value", "spelled"), [pytest.param(v, s, id=n) for n, v, s in ACCEPTED])
def test_accepted_numbers_are_spelled_as_json_stringify_does(
    where: str, value: Any, spelled: str
) -> None:
    placement, template, _ = PLACEMENTS[where]
    assert placement(value).json == template % spelled


@pytest.mark.parametrize("where", PLACEMENTS)
@pytest.mark.parametrize(("value", "rule"), [pytest.param(v, r, id=n) for n, v, r in REJECTED])
def test_rejected_numbers_name_the_path_and_the_rule(where: str, value: Any, rule: str) -> None:
    placement, _, path = PLACEMENTS[where]
    error = InvalidContextError if where == "context" else InvalidActorError
    with pytest.raises(error) as raised:
        placement(value)
    message = str(raised.value)
    assert message.startswith(f"{path} ")
    assert rule in message
    assert type(raised.value) is error


@pytest.mark.parametrize(
    "value", [2**53, float(2**53), 1e16, 1.5, 12345.678, Decimal("31337")], ids=str
)
def test_the_message_never_holds_the_value(value: Any) -> None:
    with pytest.raises(InvalidActorError) as raised:
        in_actor(value)
    assert str(value) not in str(raised.value)
    assert repr(value) not in str(raised.value)


def test_the_stored_extra_holds_the_converted_int() -> None:
    actor = Actor.user("u", extra={"n": 1.0, "l": [2.0, {"m": -0.0}]})
    assert actor.extra == {"n": 1, "l": [2, {"m": 0}]}
    assert type(actor.extra["n"]) is int
    nested = actor.extra["l"]
    assert isinstance(nested, list)
    assert type(nested[0]) is int


def test_a_bool_is_not_a_number() -> None:
    actor = Actor.user("u", extra={"t": True, "f": False})
    assert actor.extra["t"] is True
    assert Scope.build(actor).json == '{"type":"user","id":"u","f":false,"t":true}'


def test_int_and_float_subclasses_are_rejected() -> None:
    class Weight(float):
        pass

    class Count(int):
        pass

    for value in (Weight(1.0), Count(1)):
        with pytest.raises(InvalidActorError, match="must be an int or a float"):
            in_actor(value)


def test_no_float_reaches_the_json() -> None:
    extra: dict[str, JSONValue] = {"a": 3.0, "b": [4.0, 5.0], "c": {"d": 6.0}}
    scope = Scope.build(Actor.user("u", extra=extra), Context(extra={"e": 7.0}))
    assert scope.json == ('{"type":"user","id":"u","context":{"e":7},"a":3,"b":[4,5],"c":{"d":6}}')
    assert "." not in scope.json
