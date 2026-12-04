"""The actor and context model of `spec/actor.md`, and its canonical JSON (`spec/transport.md`).

Every value is validated when it is built, so an invalid actor fails where it is written, not at
the first query. `Scope` holds the canonical JSON, its unpadded base64url encoding and the
trailing comment, computed once.
"""

from __future__ import annotations

import base64
import json
import math
import numbers
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, NoReturn, TypeAlias, cast, final

from auditstream.errors import (
    InvalidActorError,
    InvalidContextError,
    PayloadTooLargeError,
)

__all__ = [
    "ACTOR_TYPES",
    "MAX_PAYLOAD_BYTES",
    "Actor",
    "ActorType",
    "Context",
    "JSONValue",
    "Principal",
    "Scope",
    "safe_request_id",
]

ActorType: TypeAlias = Literal["user", "api_key", "ai_agent", "service", "system"]
JSONValue: TypeAlias = "str | int | float | bool | list[JSONValue] | dict[str, JSONValue] | None"

ACTOR_TYPES: frozenset[str] = frozenset({"user", "api_key", "ai_agent", "service", "system"})

#: Limit of the compact UTF-8 JSON of the actor and its context (`spec/actor.md`, "Size limit").
MAX_PAYLOAD_BYTES = 512
#: The largest integer that JavaScript represents exactly, so both SDKs spell it the same way.
MAX_SAFE_INTEGER = 2**53 - 1
# Each level of nesting costs at least two bytes ("[]"), so deeper values never fit the limit.
_MAX_DEPTH = MAX_PAYLOAD_BYTES // 2

# The keys each object sets itself; `extra` cannot hold them.
_ACTOR_KEYS = frozenset({"type", "id", "onBehalfOf", "tenant", "context"})
_PRINCIPAL_KEYS = frozenset({"type", "id", "tenant", "onBehalfOf"})
_CONTEXT_KEYS = ("requestId", "source", "ip", "userAgent")

_ErrorClass: TypeAlias = type[InvalidActorError] | type[InvalidContextError]


def _fail(error: _ErrorClass, message: str) -> NoReturn:
    raise error(message)


def _redacted_repr(obj: object, names: tuple[str, ...]) -> str:
    """`Name(type='user', id=..., ...)`: the fields set, never their values, which may be
    personal data (`spec/actor.md`, privacy rule); only `type`, from a fixed set, is shown."""
    parts = []
    for name in names:
        value = getattr(obj, name)
        if name == "type":
            parts.append(f"type={value!r}")
        elif isinstance(value, Principal):
            parts.append(f"{name}={value!r}")
        elif value:
            parts.append(f"{name}=...")
    return f"{type(obj).__name__}({', '.join(parts)})"


def _check_text(value: str, where: str, error: _ErrorClass) -> None:
    """Reject NUL and lone surrogates, which PostgreSQL cannot store (`spec/actor.md`)."""
    if "\x00" in value:
        _fail(error, f"{where} must not contain NUL (U+0000)")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        # `from None`: the chained error's `object` would hold the value.
        raise error(f"{where} must not contain a lone surrogate") from None


def _non_empty_text(value: object, where: str, error: _ErrorClass) -> str:
    if not isinstance(value, str) or not value:
        _fail(error, f"{where} must be a non-empty string")
    _check_text(value, where, error)
    return str.__str__(value)


def _optional_text(value: object, where: str, error: _ErrorClass) -> str | None:
    return None if value is None else _non_empty_text(value, where, error)


def _number(value: int | float, where: str, error: _ErrorClass) -> int:
    """The numbers rule (DESIGN 1.2): the spelling must equal what `JSON.stringify` writes."""
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            _fail(error, f"{where} must be a finite number")
        if not value.is_integer():
            _fail(error, f"{where} must be an integral number")
        value = int(value)
    if not -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER:
        _fail(error, f"{where} must lie within -(2**53 - 1) and 2**53 - 1")
    return value


def _key(key: object, where: str, error: _ErrorClass) -> str:
    if not isinstance(key, str):
        _fail(error, f"{where} has a key that is not a string")
    if "\x00" in key:
        _fail(error, f"{where} has a key that contains NUL (U+0000)")
    try:
        key.encode("utf-8")
    except UnicodeEncodeError:
        raise error(f"{where} has a key that contains a lone surrogate") from None
    return str.__str__(key)


def _utf16(key: str) -> bytes:
    """The sort key of unknown keys: UTF-16 code units (DESIGN 9.4), not JavaScript's
    integer-like keys first (`spec/transport.md`, "Canonical JSON and base64url encoding")."""
    return key.encode("utf-16-be")


def _json_value(value: object, where: str, error: _ErrorClass, depth: int = 0) -> JSONValue:
    """A validated, normalized copy of a JSON value: plain `dict`, `list`, `str` and `int`.
    Objects come out with their keys in canonical order, at every level."""
    if depth > _MAX_DEPTH:
        raise PayloadTooLargeError(
            f"{where} is nested more than {_MAX_DEPTH} levels deep, which cannot fit in "
            f"{MAX_PAYLOAD_BYTES} bytes"
        )
    if value is None or type(value) is bool:
        return value
    if type(value) is int or type(value) is float:
        return _number(value, where, error)
    if isinstance(value, str):
        _check_text(value, where, error)
        return str.__str__(value)
    if isinstance(value, Mapping):
        copied: dict[str, JSONValue] = {}
        for raw_key, item in value.items():
            key = _key(raw_key, where, error)
            copied[key] = _json_value(item, f"{where}[{key!r}]", error, depth + 1)
        return {key: copied[key] for key in sorted(copied, key=_utf16)}
    if isinstance(value, list | tuple):
        return [
            _json_value(item, f"{where}[{index}]", error, depth + 1)
            for index, item in enumerate(value)
        ]
    if isinstance(value, numbers.Number):
        # Decimal, Fraction, NumPy scalars, int and float subclasses: their JSON spelling could
        # differ from the TypeScript SDK's.
        _fail(error, f"{where} must be an int or a float, not {type(value).__name__}")
    _fail(error, f"{where} must be a JSON value, not {type(value).__name__}")


def _extra(
    value: object, where: str, error: _ErrorClass, reserved: frozenset[str] | tuple[str, ...]
) -> dict[str, JSONValue]:
    """The unknown keys of an object, in canonical order: JSON values that set no known key."""
    if not isinstance(value, Mapping):
        _fail(error, f"{where} must be a mapping")
    copied = cast("dict[str, JSONValue]", _json_value(value, where, error))
    for key in copied:
        if key in reserved:
            _fail(error, f"{where} must not hold the key {key!r}, which has its own field")
    return copied


def _freeze(extra: dict[str, JSONValue]) -> Mapping[str, JSONValue]:
    """Read-only, over copied containers: a caller's later change cannot alter it."""
    return MappingProxyType(extra)


def _actor_type(value: object, where: str) -> ActorType:
    if not isinstance(value, str) or value not in ACTOR_TYPES:
        _fail(InvalidActorError, f"{where}.type must be one of {', '.join(sorted(ACTOR_TYPES))}")
    return cast("ActorType", str.__str__(value))


def _mapping(value: object, where: str, error: _ErrorClass) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        _fail(error, f"{where} must be a JSON object")
    for key in value:
        _key(key, where, error)
    return cast("Mapping[str, object]", value)


def _present_text(data: Mapping[str, object], key: str, where: str, error: _ErrorClass) -> object:
    """A known optional key of a dict: absent is `None`; present, it must be a non-empty string."""
    if key not in data:
        return None
    return _non_empty_text(data[key], where, error)


@dataclass(frozen=True, slots=True)
class Principal:
    """The actor on whose behalf another actor acted (`onBehalfOf`). It has no `on_behalf_of`."""

    type: ActorType
    id: str
    tenant: str | None = None
    extra: Mapping[str, JSONValue] = field(default_factory=dict, hash=False)

    def __repr__(self) -> str:
        return _redacted_repr(self, ("type", "id", "tenant", "extra"))

    def __post_init__(self) -> None:
        where = "actor.onBehalfOf"
        object.__setattr__(self, "type", _actor_type(self.type, where))
        object.__setattr__(self, "id", _non_empty_text(self.id, f"{where}.id", InvalidActorError))
        tenant = _optional_text(self.tenant, f"{where}.tenant", InvalidActorError)
        object.__setattr__(self, "tenant", tenant)
        extra = _extra(self.extra, f"{where}.extra", InvalidActorError, _PRINCIPAL_KEYS)
        object.__setattr__(self, "extra", _freeze(extra))

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Principal:
        """A principal from its JSON object, whose keys are those of `spec/actor.md`."""
        where = "actor.onBehalfOf"
        data = _mapping(data, where, InvalidActorError)
        if "onBehalfOf" in data:
            _fail(InvalidActorError, f"{where} must not hold onBehalfOf (one level at most)")
        return cls(
            type=cast("ActorType", data.get("type")),
            id=cast("str", data.get("id")),
            tenant=cast(
                "str | None", _present_text(data, "tenant", f"{where}.tenant", InvalidActorError)
            ),
            extra=cast(
                "Mapping[str, JSONValue]",
                {key: value for key, value in data.items() if key not in _PRINCIPAL_KEYS},
            ),
        )

    def to_dict(self) -> dict[str, JSONValue]:
        """The canonical JSON object: `type`, `id`, `tenant`, then the unknown keys."""
        result: dict[str, JSONValue] = {"type": self.type, "id": self.id}
        if self.tenant is not None:
            result["tenant"] = self.tenant
        extra = _extra(self.extra, "actor.onBehalfOf.extra", InvalidActorError, _PRINCIPAL_KEYS)
        for key in extra:
            result[key] = extra[key]
        return result


@dataclass(frozen=True, slots=True)
class Actor:
    """Who made a change (`spec/actor.md`): one of five types, an ID and optional fields."""

    type: ActorType
    id: str
    on_behalf_of: Principal | None = None
    tenant: str | None = None
    extra: Mapping[str, JSONValue] = field(default_factory=dict, hash=False)

    def __repr__(self) -> str:
        return _redacted_repr(self, ("type", "id", "on_behalf_of", "tenant", "extra"))

    def __post_init__(self) -> None:
        object.__setattr__(self, "type", _actor_type(self.type, "actor"))
        object.__setattr__(self, "id", _non_empty_text(self.id, "actor.id", InvalidActorError))
        if self.on_behalf_of is not None and not isinstance(self.on_behalf_of, Principal):
            _fail(InvalidActorError, "actor.onBehalfOf must be a Principal")
        tenant = _optional_text(self.tenant, "actor.tenant", InvalidActorError)
        object.__setattr__(self, "tenant", tenant)
        extra = _extra(self.extra, "actor.extra", InvalidActorError, _ACTOR_KEYS)
        object.__setattr__(self, "extra", _freeze(extra))

    @classmethod
    def user(
        cls,
        id: str,
        *,
        on_behalf_of: Principal | None = None,
        tenant: str | None = None,
        extra: Mapping[str, JSONValue] | None = None,
    ) -> Actor:
        """An actor of type `user`."""
        return cls("user", id, on_behalf_of, tenant, {} if extra is None else extra)

    @classmethod
    def api_key(
        cls,
        id: str,
        *,
        on_behalf_of: Principal | None = None,
        tenant: str | None = None,
        extra: Mapping[str, JSONValue] | None = None,
    ) -> Actor:
        """An actor of type `api_key`."""
        return cls("api_key", id, on_behalf_of, tenant, {} if extra is None else extra)

    @classmethod
    def ai_agent(
        cls,
        id: str,
        *,
        on_behalf_of: Principal | None = None,
        tenant: str | None = None,
        extra: Mapping[str, JSONValue] | None = None,
    ) -> Actor:
        """An actor of type `ai_agent`."""
        return cls("ai_agent", id, on_behalf_of, tenant, {} if extra is None else extra)

    @classmethod
    def service(
        cls,
        id: str,
        *,
        on_behalf_of: Principal | None = None,
        tenant: str | None = None,
        extra: Mapping[str, JSONValue] | None = None,
    ) -> Actor:
        """An actor of type `service`."""
        return cls("service", id, on_behalf_of, tenant, {} if extra is None else extra)

    @classmethod
    def system(
        cls,
        id: str,
        *,
        on_behalf_of: Principal | None = None,
        tenant: str | None = None,
        extra: Mapping[str, JSONValue] | None = None,
    ) -> Actor:
        """An actor of type `system`."""
        return cls("system", id, on_behalf_of, tenant, {} if extra is None else extra)

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Actor:
        """An actor from its JSON object (`onBehalfOf`, ...). A `context` key is refused here:
        `Scope.from_payload` reads a payload that holds one."""
        data = _mapping(data, "actor", InvalidActorError)
        if "context" in data:
            _fail(InvalidActorError, "actor must not hold context; use Scope.from_payload")
        on_behalf_of = None
        if "onBehalfOf" in data:
            on_behalf_of = Principal.from_dict(cast("Mapping[str, object]", data["onBehalfOf"]))
        return cls(
            type=cast("ActorType", data.get("type")),
            id=cast("str", data.get("id")),
            on_behalf_of=on_behalf_of,
            tenant=cast(
                "str | None", _present_text(data, "tenant", "actor.tenant", InvalidActorError)
            ),
            extra=cast(
                "Mapping[str, JSONValue]",
                {key: value for key, value in data.items() if key not in _ACTOR_KEYS},
            ),
        )

    def to_dict(self) -> dict[str, JSONValue]:
        """The canonical JSON object: `type`, `id`, `onBehalfOf`, `tenant`, then the unknown
        keys. It has no `context`, which belongs to the scope."""
        return _actor_payload(self, None)


@dataclass(frozen=True, slots=True)
class Context:
    """Where a change came from. `ip` and `user_agent` are opt-in (`spec/actor.md`)."""

    request_id: str | None = None
    source: str | None = None
    ip: str | None = None
    user_agent: str | None = None
    extra: Mapping[str, JSONValue] = field(default_factory=dict, hash=False)

    def __repr__(self) -> str:
        return _redacted_repr(self, ("request_id", "source", "ip", "user_agent", "extra"))

    def __post_init__(self) -> None:
        names = ("request_id", "source", "ip", "user_agent")
        for name, key in zip(names, _CONTEXT_KEYS, strict=True):
            value = _optional_text(getattr(self, name), f"context.{key}", InvalidContextError)
            object.__setattr__(self, name, value)
        extra = _extra(self.extra, "context.extra", InvalidContextError, _CONTEXT_KEYS)
        object.__setattr__(self, "extra", _freeze(extra))

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Context:
        """A context from its JSON object (`requestId`, `source`, `ip`, `userAgent`, ...)."""
        data = _mapping(data, "context", InvalidContextError)
        request_id, source, ip, user_agent = (
            cast("str | None", _present_text(data, key, f"context.{key}", InvalidContextError))
            for key in _CONTEXT_KEYS
        )
        extra = {key: value for key, value in data.items() if key not in _CONTEXT_KEYS}
        return cls(request_id, source, ip, user_agent, cast("Mapping[str, JSONValue]", extra))

    def to_dict(self) -> dict[str, JSONValue]:
        """The canonical JSON object: `requestId`, `source`, `ip`, `userAgent`, then the
        unknown keys."""
        known = (self.request_id, self.source, self.ip, self.user_agent)
        result: dict[str, JSONValue] = {
            key: value for key, value in zip(_CONTEXT_KEYS, known, strict=True) if value is not None
        }
        extra = _extra(self.extra, "context.extra", InvalidContextError, _CONTEXT_KEYS)
        for key in extra:
            result[key] = extra[key]
        return result


def _actor_payload(actor: Actor, context: Context | None) -> dict[str, JSONValue]:
    """The canonical payload: `type`, `id`, `onBehalfOf`, `tenant`, `context`, then the actor's
    unknown keys (`spec/transport.md`, "Canonical JSON and base64url encoding")."""
    result: dict[str, JSONValue] = {"type": actor.type, "id": actor.id}
    if actor.on_behalf_of is not None:
        result["onBehalfOf"] = actor.on_behalf_of.to_dict()
    if actor.tenant is not None:
        result["tenant"] = actor.tenant
    if context is not None:
        result["context"] = context.to_dict()
    # Validated again: a nested container of `extra` is a copy, but a caller can still reach it.
    extra = _extra(actor.extra, "actor.extra", InvalidActorError, _ACTOR_KEYS)
    for key in extra:
        result[key] = extra[key]
    return result


def _is_empty(context: Context) -> bool:
    """No key is populated: a scope drops such a context, as the TypeScript SDK does."""
    known = (context.request_id, context.source, context.ip, context.user_agent)
    return all(value is None for value in known) and not context.extra


_SCOPE_FIELDS = ("actor", "context", "json", "encoded", "comment")


@final
class Scope:
    """A validated actor and context, with their canonical JSON, base64url and comment.

    Built only by `Scope.build` and `Scope.from_payload`, and immutable. `json` is the value of
    the `set_config` transport; `comment` is the trailing comment that tags a statement.
    """

    __slots__ = _SCOPE_FIELDS

    actor: Actor
    context: Context | None
    json: str
    encoded: str
    comment: str

    def __init__(self) -> None:
        raise TypeError("use Scope.build() or Scope.from_payload()")

    @classmethod
    def build(
        cls,
        actor: Actor | Mapping[str, object],
        context: Context | Mapping[str, object] | None = None,
    ) -> Scope:
        """The scope of an actor and an optional context. A context with no populated key is
        dropped. Raises `InvalidActorError`, `InvalidContextError` or `PayloadTooLargeError`."""
        if not isinstance(actor, Actor):
            actor = Actor.from_dict(actor)
        if context is not None and not isinstance(context, Context):
            context = Context.from_dict(context)
        if context is not None and _is_empty(context):
            context = None

        payload = _actor_payload(actor, context)
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        data = text.encode("utf-8")
        if len(data) > MAX_PAYLOAD_BYTES:
            raise PayloadTooLargeError(
                f"the canonical JSON of the actor and its context is {len(data)} UTF-8 bytes, "
                f"over the limit of {MAX_PAYLOAD_BYTES}"
            )
        encoded = base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

        scope = object.__new__(cls)
        values = (actor, context, text, encoded, f"/*auditstream='{encoded}'*/")
        for name, value in zip(_SCOPE_FIELDS, values, strict=True):
            object.__setattr__(scope, name, value)
        return scope

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> Scope:
        """The scope of an actor JSON object that may hold its `context`, as in the spec."""
        payload = _mapping(payload, "actor", InvalidActorError)
        # The actor first, then the context, as the TypeScript SDK does (F-055).
        actor = Actor.from_dict({key: value for key, value in payload.items() if key != "context"})
        context = None
        if "context" in payload:
            context = Context.from_dict(
                _mapping(payload["context"], "context", InvalidContextError)
            )
        return cls.build(actor, context)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(f"Scope is immutable: cannot set {name!r}")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"Scope is immutable: cannot delete {name!r}")

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Scope) and other.json == self.json

    def __hash__(self) -> int:
        return hash(self.json)

    def __repr__(self) -> str:
        return f"Scope(actor={self.actor!r}, context={self.context!r})"


_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]+")


def safe_request_id(value: str | None, max_length: int = 64) -> str | None:
    """`value` when it is safe as `Context.request_id`, otherwise `None`. Never truncates.

    For client-supplied IDs such as an `X-Request-Id` header, which would otherwise make the
    scope fail with `InvalidContextError` or `PayloadTooLargeError`. A safe value has 1 to
    `max_length` characters from `A-Z`, `a-z`, `0-9`, `.`, `_` and `-`, like the TypeScript
    SDK's `safeRequestId`.
    """
    if not isinstance(value, str) or not value or len(value) > max_length:
        return None
    return str.__str__(value) if _REQUEST_ID.fullmatch(value) else None
