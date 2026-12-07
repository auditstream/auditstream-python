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

# The keys each object sets itself; `extra` cannot hold them.
_ACTOR_KEYS = frozenset({"type", "id", "onBehalfOf", "tenant", "context"})
_PRINCIPAL_KEYS = frozenset({"type", "id", "tenant", "onBehalfOf"})
_CONTEXT_KEYS = ("requestId", "source", "ip", "userAgent")

_ErrorClass: TypeAlias = type[InvalidActorError] | type[InvalidContextError]
_SURROGATE = re.compile("[\ud800-\udfff]")


class _Budget:
    """A running lower bound of an object's canonical JSON size, spent while it is validated.

    Each value is charged no more bytes than its JSON takes (one per code point of a string, plus
    quotes), so a payload that fits is never refused, and one that cannot fit is refused before
    its copy, its JSON text or its UTF-8 encoding grows with the input (F-005).
    """

    __slots__ = ("left",)

    def __init__(self) -> None:
        self.left = MAX_PAYLOAD_BYTES

    def spend(self, size: int, where: str) -> None:
        self.left -= size
        if self.left < 0:
            raise PayloadTooLargeError(
                f"{where} makes the canonical JSON longer than {MAX_PAYLOAD_BYTES} UTF-8 bytes"
            )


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


def _check_chars(value: str, where: str, error: _ErrorClass) -> None:
    """Reject NUL and lone surrogates, which PostgreSQL cannot store (`spec/actor.md`), without
    copying the value."""
    if "\x00" in value:
        _fail(error, f"{where} must not contain NUL (U+0000)")
    if _SURROGATE.search(value):
        # `from None`, as when `encode` found it: no chained error may carry the value.
        raise error(f"{where} must not contain a lone surrogate") from None


def _check_text(value: str, where: str, error: _ErrorClass, budget: _Budget | None = None) -> None:
    """`_check_chars`, then charge the budget."""
    _check_chars(value, where, error)
    (budget or _Budget()).spend(len(value) + 2, where)


def _require_text(value: object, where: str, error: _ErrorClass) -> str:
    if not isinstance(value, str) or not value:
        _fail(error, f"{where} must be a non-empty string")
    return value


def _non_empty_text(
    value: object, where: str, error: _ErrorClass, budget: _Budget | None = None
) -> str:
    _check_text(_require_text(value, where, error), where, error, budget)
    return str.__str__(value)


def _optional_text(
    value: object, where: str, error: _ErrorClass, budget: _Budget | None = None
) -> str | None:
    return None if value is None else _non_empty_text(value, where, error, budget)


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


def _key(key: object, where: str, error: _ErrorClass, budget: _Budget | None = None) -> str:
    if not isinstance(key, str):
        _fail(error, f"{where} has a key that is not a string")
    if "\x00" in key:
        _fail(error, f"{where} has a key that contains NUL (U+0000)")
    if _SURROGATE.search(key):
        raise error(f"{where} has a key that contains a lone surrogate") from None
    (budget or _Budget()).spend(len(key) + 3, where)  # `"key":`
    return str.__str__(key)


def _utf16(key: str) -> bytes:
    """The sort key of unknown keys: UTF-16 code units (DESIGN 9.4), not JavaScript's
    integer-like keys first (`spec/transport.md`, "Canonical JSON and base64url encoding")."""
    return key.encode("utf-16-be")


def _json_value(value: object, where: str, error: _ErrorClass, budget: _Budget) -> JSONValue:
    """A validated, normalized copy of a JSON value: plain `dict`, `list`, `str` and `int`.
    Objects come out with their keys in canonical order, at every level. Each container costs
    two bytes of the budget, which also bounds the nesting (at most 256 levels, no recursion
    problem)."""
    if value is None or type(value) is bool:
        budget.spend(4, where)  # null, true, false
        return value
    if type(value) is int or type(value) is float:
        budget.spend(1, where)
        return _number(value, where, error)
    if isinstance(value, str):
        _check_text(value, where, error, budget)
        return str.__str__(value)
    if isinstance(value, Mapping):
        budget.spend(2, where)
        copied: dict[str, JSONValue] = {}
        for raw_key, item in value.items():
            key = _key(raw_key, where, error, budget)
            copied[key] = _json_value(item, f"{where}[{key!r}]", error, budget)
        return {key: copied[key] for key in sorted(copied, key=_utf16)}
    if isinstance(value, list | tuple):
        budget.spend(2, where)
        return [
            _json_value(item, f"{where}[{index}]", error, budget)
            for index, item in enumerate(value)
        ]
    if isinstance(value, numbers.Number):
        # Decimal, Fraction, NumPy scalars, int and float subclasses: their JSON spelling could
        # differ from the TypeScript SDK's.
        _fail(error, f"{where} must be an int or a float, not {type(value).__name__}")
    _fail(error, f"{where} must be a JSON value, not {type(value).__name__}")


def _extra(
    value: object,
    where: str,
    error: _ErrorClass,
    reserved: frozenset[str] | tuple[str, ...],
    budget: _Budget | None = None,
) -> dict[str, JSONValue]:
    """The unknown keys of an object, in canonical order: JSON values that set no known key."""
    if not isinstance(value, Mapping):
        _fail(error, f"{where} must be a mapping")
    copied = cast("dict[str, JSONValue]", _json_value(value, where, error, budget or _Budget()))
    for key in copied:
        if key in reserved:
            _fail(error, f"{where} must not hold the key {key!r}, which has its own field")
    return copied


class _ReadOnlyDict(dict[str, JSONValue]):
    """The `extra` of a model: a `dict` whose mutating methods raise `TypeError` (S-013).

    Not a `MappingProxyType`, which `copy.deepcopy` and `pickle` refuse. Built only by `_freeze`;
    `__reduce__` rebuilds it read-only, and calling the class, as `dataclasses.asdict` and
    `copy.copy` do for a `dict` subclass, gives a plain `dict`.
    """

    __slots__ = ()

    def __new__(cls, *args: Any, **kwargs: Any) -> dict[str, JSONValue]:  # type: ignore[misc]
        return dict(*args, **kwargs)

    def __reduce__(self) -> tuple[Any, ...]:
        return (_freeze, (dict(self),))

    def _read_only(self, *args: object, **kwargs: object) -> NoReturn:
        raise TypeError("extra is read-only")

    __setitem__ = __delitem__ = __ior__ = _read_only
    clear = pop = popitem = setdefault = update = _read_only


def _freeze(extra: dict[str, JSONValue]) -> Mapping[str, JSONValue]:
    """Read-only, over copied containers: a caller's later change cannot alter it."""
    frozen = dict.__new__(_ReadOnlyDict)
    dict.update(frozen, extra)
    return frozen


def _actor_type(value: object, where: str) -> ActorType:
    if not isinstance(value, str) or value not in ACTOR_TYPES:
        _fail(InvalidActorError, f"{where}.type must be one of {', '.join(sorted(ACTOR_TYPES))}")
    return cast("ActorType", str.__str__(value))


def _mapping(value: object, where: str, error: _ErrorClass) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        _fail(error, f"{where} must be a JSON object")
    if len(value) > MAX_PAYLOAD_BYTES // 4:
        # Each key costs at least four bytes (`"":0`): no need to read them all (F-005).
        raise PayloadTooLargeError(f"{where} has too many keys to fit in {MAX_PAYLOAD_BYTES} bytes")
    for key in value:
        _key(key, where, error)
    return cast("Mapping[str, object]", value)


def _actor_core(data: object, where: str, nested: bool) -> Mapping[str, object]:
    """The first checks of the TypeScript SDK's `readValidatedActorCore`: the shape, `type`, `id`
    and `tenant` by key lookup, before any other key, content or size is read (F-055)."""
    if not isinstance(data, Mapping):
        _fail(InvalidActorError, f"{where} must be a JSON object")
    _actor_type(data.get("type"), where)
    _require_text(data.get("id"), f"{where}.id", InvalidActorError)
    if nested and "onBehalfOf" in data:
        _fail(InvalidActorError, f"{where} must not hold onBehalfOf (one level at most)")
    if "tenant" in data:
        _require_text(data["tenant"], f"{where}.tenant", InvalidActorError)
    return cast("Mapping[str, object]", data)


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
        where, budget = "actor.onBehalfOf", _Budget()
        object.__setattr__(self, "type", _actor_type(self.type, where))
        text = _non_empty_text(self.id, f"{where}.id", InvalidActorError, budget)
        object.__setattr__(self, "id", text)
        tenant = _optional_text(self.tenant, f"{where}.tenant", InvalidActorError, budget)
        object.__setattr__(self, "tenant", tenant)
        extra = _extra(self.extra, f"{where}.extra", InvalidActorError, _PRINCIPAL_KEYS, budget)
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
        budget = _Budget()
        object.__setattr__(self, "type", _actor_type(self.type, "actor"))
        text = _non_empty_text(self.id, "actor.id", InvalidActorError, budget)
        object.__setattr__(self, "id", text)
        if self.on_behalf_of is not None and not isinstance(self.on_behalf_of, Principal):
            _fail(InvalidActorError, "actor.onBehalfOf must be a Principal")
        tenant = _optional_text(self.tenant, "actor.tenant", InvalidActorError, budget)
        object.__setattr__(self, "tenant", tenant)
        extra = _extra(self.extra, "actor.extra", InvalidActorError, _ACTOR_KEYS, budget)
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
        names, budget = ("request_id", "source", "ip", "user_agent"), _Budget()
        for name, key in zip(names, _CONTEXT_KEYS, strict=True):
            where = f"context.{key}"
            value = _optional_text(getattr(self, name), where, InvalidContextError, budget)
            object.__setattr__(self, name, value)
        extra = _extra(self.extra, "context.extra", InvalidContextError, _CONTEXT_KEYS, budget)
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
        # The order of the TypeScript SDK's serializeCanonicalPayload (transport.ts), so that a
        # payload invalid in several ways raises the same code (F-055). First the shapes: the
        # actor's type, id and tenant, onBehalfOf's, then the context and its known keys.
        payload = _actor_core(payload, "actor", nested=False)
        if "onBehalfOf" in payload:
            _actor_core(payload["onBehalfOf"], "actor.onBehalfOf", nested=True)
        context = None
        if "context" in payload:
            context = payload["context"]
            if not isinstance(context, Mapping):
                _fail(InvalidContextError, "context must be a JSON object")
            for key in _CONTEXT_KEYS:
                if key in context:
                    _require_text(context[key], f"context.{key}", InvalidContextError)
        # Then the contents: the actor's known part, the context, the actor's unknown keys. The
        # size comes last in TypeScript; here a value that cannot fit stops the reading of its
        # object at once, so that it costs no memory that grows with it (F-005).
        _check_chars(cast("str", payload["id"]), "actor.id", InvalidActorError)
        if "tenant" in payload:
            _check_chars(cast("str", payload["tenant"]), "actor.tenant", InvalidActorError)
        if "onBehalfOf" in payload:
            Principal.from_dict(cast("Mapping[str, object]", payload["onBehalfOf"]))
        if context is not None:
            context = Context.from_dict(cast("Mapping[str, object]", context))
        payload = _mapping(payload, "actor", InvalidActorError)  # before the copy
        actor = Actor.from_dict({key: value for key, value in payload.items() if key != "context"})
        return cls.build(actor, context)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(f"Scope is immutable: cannot set {name!r}")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"Scope is immutable: cannot delete {name!r}")

    def __reduce__(self) -> tuple[Any, ...]:
        # `copy` and `pickle` build it again, validated, instead of setting its slots (S-013).
        return (Scope.build, (self.actor, self.context))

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
