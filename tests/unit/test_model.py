"""The actor and context model: validation (`spec/actor.md`, `spec/transport.md` "Malformed
inputs and validation parity"), canonical JSON and base64url, immutability."""

from __future__ import annotations

import base64
import copy
import dataclasses
import json
import pickle
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

import auditstream
from auditstream import (
    Actor,
    AuditstreamError,
    Context,
    InvalidActorError,
    InvalidContextError,
    PayloadTooLargeError,
    Principal,
    Scope,
    errors,
    safe_request_id,
)
from auditstream.transport import decode_sql, encode

# Worked examples of spec/transport.md, "Canonical JSON and base64url encoding".
MINIMAL_JSON = '{"type":"user","id":"usr_42"}'
MINIMAL_ENCODED = "eyJ0eXBlIjoidXNlciIsImlkIjoidXNyXzQyIn0"
AGENT_JSON = (
    '{"type":"ai_agent","id":"billing-agent","onBehalfOf":{"type":"user","id":"usr_42"},'
    '"tenant":"org_acme"}'
)
AGENT_ENCODED = (
    "eyJ0eXBlIjoiYWlfYWdlbnQiLCJpZCI6ImJpbGxpbmctYWdlbnQiLCJvbkJlaGFsZk9mIjp7InR5cGUiOiJ1c2VyIi"
    "wiaWQiOiJ1c3JfNDIifSwidGVuYW50Ijoib3JnX2FjbWUifQ"
)


# Worked examples


def test_minimal_user_worked_example() -> None:
    scope = Scope.build(Actor.user("usr_42"))
    # The spec calls it 30 bytes; the text it shows is 29.
    assert scope.json == MINIMAL_JSON
    assert scope.encoded == MINIMAL_ENCODED
    assert scope.comment == f"/*auditstream='{MINIMAL_ENCODED}'*/"
    assert encode(Actor.user("usr_42")) == MINIMAL_ENCODED


def test_ai_agent_worked_example() -> None:
    actor = Actor.ai_agent(
        "billing-agent", on_behalf_of=Principal("user", "usr_42"), tenant="org_acme"
    )
    scope = Scope.build(actor)
    assert scope.json == AGENT_JSON
    assert len(scope.json.encode()) == 103
    assert scope.encoded == AGENT_ENCODED
    assert len(scope.encoded) == 138


@pytest.mark.parametrize("kind", ["user", "api_key", "ai_agent", "service", "system"])
def test_each_constructor_sets_its_type(kind: str) -> None:
    actor = getattr(Actor, kind)("x", tenant="t")
    assert actor == Actor(kind, "x", tenant="t")  # type: ignore[arg-type]
    assert Scope.build(actor).json == f'{{"type":"{kind}","id":"x","tenant":"t"}}'


# Validation: one case per bullet of "Malformed inputs" that applies to an encoder.

A = InvalidActorError
C = InvalidContextError
USER = {"type": "user", "id": "u"}
AGENT = {"type": "ai_agent", "id": "a"}

# (case, payload, error, part of the message)
ACTOR_PAYLOADS: list[tuple[str, Mapping[str, Any], type[AuditstreamError], str]] = [
    ("missing-type", {"id": "u"}, A, "actor.type must be one of"),
    ("non-string-type", {"type": 1, "id": "u"}, A, "actor.type must be one of"),
    ("unknown-type", {"type": "bot", "id": "u"}, A, "actor.type must be one of"),
    ("missing-id", {"type": "user"}, A, "actor.id must be a non-empty string"),
    ("non-string-id", {"type": "user", "id": 42}, A, "actor.id must be"),
    ("empty-id", {"type": "user", "id": ""}, A, "actor.id must be"),
    ("empty-tenant", {**USER, "tenant": ""}, A, "actor.tenant"),
    ("null-tenant", {**USER, "tenant": None}, A, "actor.tenant"),
    ("number-tenant", {**USER, "tenant": 3}, A, "actor.tenant"),
    ("obo-not-object", {**AGENT, "onBehalfOf": "u"}, A, "actor.onBehalfOf must be a JSON object"),
    ("obo-null", {**AGENT, "onBehalfOf": None}, A, "actor.onBehalfOf must be a JSON object"),
    ("obo-bad-type", {**AGENT, "onBehalfOf": {"type": "x", "id": "u"}}, A, "onBehalfOf.type"),
    ("obo-empty-id", {**AGENT, "onBehalfOf": {"type": "user", "id": ""}}, A, "onBehalfOf.id"),
    ("obo-empty-tenant", {**AGENT, "onBehalfOf": {**USER, "tenant": ""}}, A, "onBehalfOf.tenant"),
    ("obo-nested", {**AGENT, "onBehalfOf": {**AGENT, "onBehalfOf": USER}}, A, "one level at most"),
    ("obo-nested-null", {**AGENT, "onBehalfOf": {**USER, "onBehalfOf": None}}, A, "one level"),
    ("context-not-object", {**USER, "context": "web"}, C, "context must be a JSON object"),
    ("context-null", {**USER, "context": None}, C, "context must be a JSON object"),
    ("context-empty-field", {**USER, "context": {"source": ""}}, C, "context.source"),
    ("context-non-string-field", {**USER, "context": {"ip": 127}}, C, "context.ip"),
    ("context-null-field", {**USER, "context": {"userAgent": None}}, C, "context.userAgent"),
    ("nul-in-id", {"type": "user", "id": "a\x00b"}, A, "actor.id must not contain NUL"),
    ("nul-in-key", {**USER, "k\x00": 1}, A, "has a key that contains NUL"),
    ("nul-deep", {**USER, "x": [{"y": ["\x00"]}]}, A, "['x'][0]['y'][0] must not contain NUL"),
    ("nul-in-context-key", {**USER, "context": {"a": {"\x00": 1}}}, C, "key that contains NUL"),
    ("surrogate-in-id", {"type": "user", "id": "a\ud800"}, A, "actor.id must not contain a lone"),
    ("surrogate-in-tenant", {**USER, "tenant": "\udfff"}, A, "lone surrogate"),
    ("surrogate-in-key", {**USER, "\udc00": 1}, A, "has a key that contains a lone surrogate"),
    ("surrogate-in-context", {**USER, "context": {"requestId": "\ud83d"}}, C, "a lone surrogate"),
    ("non-string-key", {**USER, 1: "x"}, A, "has a key that is not a string"),
    ("non-json-value", {**USER, "x": {1, 2}}, A, "actor.extra['x'] must be a JSON value, not set"),
    ("bytes-value", {**USER, "x": b"raw"}, A, "must be a JSON value, not bytes"),
]


@pytest.mark.parametrize(
    ("payload", "error", "message"),
    [pytest.param(p, e, m, id=name) for name, p, e, m in ACTOR_PAYLOADS],
)
def test_malformed_payload_is_rejected(
    payload: Mapping[str, Any], error: type[AuditstreamError], message: str
) -> None:
    with pytest.raises(error) as raised:
        Scope.from_payload(payload)
    assert type(raised.value) is error
    assert message in str(raised.value)


def test_payload_that_is_not_an_object() -> None:
    with pytest.raises(InvalidActorError, match="actor must be a JSON object"):
        Scope.from_payload(["user"])  # type: ignore[arg-type]


def test_keyword_constructors_validate_too() -> None:
    with pytest.raises(InvalidActorError):
        Actor("robot", "x")  # type: ignore[arg-type]
    with pytest.raises(InvalidActorError):
        Actor.user("")
    with pytest.raises(InvalidActorError):
        Actor.user("u", tenant="")
    with pytest.raises(InvalidActorError, match=r"actor\.onBehalfOf must be a Principal"):
        Actor.ai_agent("a", on_behalf_of=Actor.user("u"))  # type: ignore[arg-type]
    with pytest.raises(InvalidActorError, match=r"actor\.onBehalfOf\.id"):
        Principal("user", "")
    with pytest.raises(InvalidContextError, match=r"context\.requestId"):
        Context(request_id="")
    with pytest.raises(InvalidContextError, match=r"context\.userAgent"):
        Context(user_agent="\x00")
    with pytest.raises(InvalidActorError, match=r"actor\.extra must be a mapping"):
        Actor.user("u", extra=[1])  # type: ignore[arg-type]


@pytest.mark.parametrize("key", ["type", "id", "onBehalfOf", "tenant", "context"])
def test_actor_extra_cannot_set_a_known_key(key: str) -> None:
    with pytest.raises(InvalidActorError, match=f"must not hold the key '{key}'"):
        Actor.user("u", extra={key: "x"})


@pytest.mark.parametrize("key", ["type", "id", "tenant", "onBehalfOf"])
def test_principal_extra_cannot_set_a_known_key(key: str) -> None:
    with pytest.raises(InvalidActorError, match=f"must not hold the key '{key}'"):
        Principal("user", "u", extra={key: "x"})


@pytest.mark.parametrize("key", ["requestId", "source", "ip", "userAgent"])
def test_context_extra_cannot_set_a_known_key(key: str) -> None:
    with pytest.raises(InvalidContextError, match=f"must not hold the key '{key}'"):
        Context(extra={key: "x"})


def test_unknown_keys_of_another_object_are_allowed() -> None:
    # spec/transport.md: unknown keys in actor, onBehalfOf and context stay permitted.
    payload = {
        "type": "ai_agent",
        "id": "a",
        "onBehalfOf": {"type": "user", "id": "u", "context": "c"},
        "context": {"type": "t"},
        "requestId": "r",
    }
    assert Scope.from_payload(payload).json == (
        '{"type":"ai_agent","id":"a","onBehalfOf":{"type":"user","id":"u","context":"c"},'
        '"context":{"type":"t"},"requestId":"r"}'
    )


def test_actor_from_dict_refuses_context() -> None:
    with pytest.raises(InvalidActorError, match=r"use Scope\.from_payload"):
        Actor.from_dict({"type": "user", "id": "u", "context": {}})


def test_messages_never_hold_values() -> None:
    secret = "s3cr3t-value"
    cases: list[Mapping[str, Any]] = [
        {"type": secret, "id": "u"},
        {"type": "user", "id": secret + "\x00"},
        {"type": "user", "id": "u", "tenant": secret + "\ud800"},
        {"type": "user", "id": "u", "x": [secret + "\x00"]},
        {"type": "user", "id": "u", "context": {"source": secret + "\x00"}},
        {"type": "user", "id": "u" * 600},
    ]
    for payload in cases:
        with pytest.raises(AuditstreamError) as raised:
            Scope.from_payload(payload)
        assert secret not in str(raised.value)
        assert "uuuu" not in str(raised.value)


# Size limit


def test_size_limit_counts_utf8_bytes() -> None:
    # 23 bytes of JSON around the ID, 244 two-byte characters, then one or two ASCII ones.
    assert len(Scope.build(Actor.user("é" * 244 + "a")).json.encode()) == 512
    with pytest.raises(PayloadTooLargeError, match="513 UTF-8 bytes, over the limit of 512"):
        Scope.build(Actor.user("é" * 244 + "ab"))


def test_size_limit_covers_the_context() -> None:
    actor = Actor.user("u")
    room = 512 - len('{"type":"user","id":"u","context":{"requestId":""}}')
    assert len(Scope.build(actor, Context(request_id="r" * room)).json.encode()) == 512
    with pytest.raises(PayloadTooLargeError):
        Scope.build(actor, Context(request_id="r" * (room + 1)))


def test_deep_nesting_is_too_large_without_recursing_forever() -> None:
    value: list[Any] = []
    for _ in range(5000):
        value = [value]
    with pytest.raises(PayloadTooLargeError, match="longer than 512 UTF-8 bytes"):
        Actor.user("u", extra={"x": value})
    cycle: list[Any] = []
    cycle.append(cycle)
    with pytest.raises(PayloadTooLargeError):
        Actor.user("u", extra={"x": cycle})


# Canonical JSON


def test_known_keys_come_first_in_fixed_order() -> None:
    actor = Actor.from_dict(
        {
            "z": 1,
            "tenant": "t",
            "onBehalfOf": {"a": 2, "tenant": "pt", "id": "p", "type": "user"},
            "id": "i",
            "type": "service",
        }
    )
    context = Context.from_dict(
        {"b": 3, "userAgent": "ua", "ip": "ip", "source": "s", "requestId": "r"}
    )
    assert Scope.build(actor, context).json == (
        '{"type":"service","id":"i","onBehalfOf":{"type":"user","id":"p","tenant":"pt","a":2},'
        '"tenant":"t","context":{"requestId":"r","source":"s","ip":"ip","userAgent":"ua","b":3},'
        '"z":1}'
    )


def test_unknown_keys_sort_by_utf16_code_units() -> None:
    # U+1F600 is the surrogate pair D83D DE00, which sorts before U+FFFF in UTF-16, after it in
    # code points. The TypeScript SDK sorts by code units. "10" before "9" is the spec's
    # lexicographic order; JavaScript would write array-index keys first (PROGRESS.md).
    keys = ["￿", "\U0001f600", "é", "b", "B", "a", "_", "10", "9"]
    actor = Actor.user("u", extra=dict.fromkeys(keys, 0))
    order = list(json.loads(Scope.build(actor).json))[2:]
    assert order == ["10", "9", "B", "_", "a", "b", "é", "\U0001f600", "￿"]


def test_nested_objects_sort_their_keys() -> None:
    actor = Actor.user("u", extra={"x": {"b": 1, "a": 2}})
    assert Scope.build(actor).json == '{"type":"user","id":"u","x":{"a":2,"b":1}}'


def test_strings_are_raw_utf8_and_escaped_as_json_stringify_does() -> None:
    actor = Actor.user("usuário-日本語-🚀", extra={"s": '"\\/\n\r\t\b\f\x01\x1f\x7f\u2028'})
    assert Scope.build(actor).json == (
        '{"type":"user","id":"usuário-日本語-🚀","s":"\\"\\\\/\\n\\r\\t\\b\\f\\u0001\\u001f\x7f\u2028"}'
    )


def test_encoded_is_unpadded_base64url_of_the_json() -> None:
    for identifier in ("a", "ab", "abc", "usr?>~?>>_?1"):
        scope = Scope.build(Actor.user(identifier))
        padded = scope.encoded + "=" * (-len(scope.encoded) % 4)
        assert base64.urlsafe_b64decode(padded).decode() == scope.json
        assert "=" not in scope.encoded
        assert set(scope.encoded) <= set(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        )


def test_an_empty_context_is_dropped() -> None:
    scope = Scope.build(Actor.user("usr_42"), Context())
    assert scope.context is None
    assert scope.json == MINIMAL_JSON
    assert Scope.from_payload({"type": "user", "id": "usr_42", "context": {}}).json == MINIMAL_JSON


def test_a_context_with_only_unknown_keys_is_kept() -> None:
    scope = Scope.build(Actor.user("u"), Context(extra={"k": "v"}))
    assert scope.context == Context(extra={"k": "v"})
    assert scope.json == '{"type":"user","id":"u","context":{"k":"v"}}'


def test_build_accepts_mappings() -> None:
    scope = Scope.build({"type": "user", "id": "usr_42"}, {"requestId": "r"})
    assert scope.actor == Actor.user("usr_42")
    assert scope.context == Context(request_id="r")


def test_to_dict_and_from_dict_round_trip() -> None:
    payload = json.loads(AGENT_JSON)
    actor = Actor.from_dict(payload)
    assert actor.to_dict() == payload
    assert json.dumps(actor.to_dict(), separators=(",", ":")) == AGENT_JSON
    context = Context.from_dict({"requestId": "r", "userAgent": "ua", "x": [1]})
    assert context == Context(request_id="r", user_agent="ua", extra={"x": [1]})
    assert context.to_dict() == {"requestId": "r", "userAgent": "ua", "x": [1]}
    principal = Principal.from_dict({"type": "user", "id": "u", "tenant": "t", "k": True})
    assert principal.to_dict() == {"type": "user", "id": "u", "tenant": "t", "k": True}


# Immutability


def test_extra_is_a_read_only_copy() -> None:
    source: dict[str, Any] = {"list": [1], "obj": {"a": 1}}
    actor = Actor.user("u", extra=source)
    source["list"].append(2)
    source["obj"]["a"] = 2
    source["new"] = 3
    assert actor.extra == {"list": [1], "obj": {"a": 1}}
    with pytest.raises(TypeError):
        actor.extra["new"] = 1  # type: ignore[index]


def test_models_survive_deepcopy_pickle_and_asdict() -> None:
    # S-013: a MappingProxyType in `extra` made copy and pickle raise TypeError.
    principal = Principal("user", "usr_1", tenant="t", extra={"p": [1]})
    actor = Actor.ai_agent("agent_1", on_behalf_of=principal, extra={"k": {"n": [1, 2]}})
    context = Context(request_id="req_1", extra={"x": 1})
    scope = Scope.build(actor, context)
    for model in (principal, actor, context, scope):
        assert copy.deepcopy(model) == model
        assert copy.copy(model) == model
        assert pickle.loads(pickle.dumps(model)) == model
    restored = pickle.loads(pickle.dumps(scope))
    assert (restored.json, restored.comment) == (scope.json, scope.comment)
    assert restored.actor.on_behalf_of == principal
    plain = dataclasses.asdict(actor)
    assert plain == {
        "type": "ai_agent",
        "id": "agent_1",
        "on_behalf_of": {"type": "user", "id": "usr_1", "tenant": "t", "extra": {"p": [1]}},
        "tenant": None,
        "extra": {"k": {"n": [1, 2]}},
    }
    assert type(plain["extra"]) is dict
    assert type(plain["on_behalf_of"]["extra"]) is dict
    plain["extra"]["k"] = 1  # a plain copy: the actor does not change
    assert dataclasses.asdict(context)["extra"] == {"x": 1}
    for copied in (actor, copy.deepcopy(actor), pickle.loads(pickle.dumps(actor))):
        assert copied.extra == {"k": {"n": [1, 2]}}
        with pytest.raises(TypeError):
            copied.extra["k"] = 1  # type: ignore[index]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda extra: extra.__delitem__("k"),
        lambda extra: extra.clear(),
        lambda extra: extra.pop("k"),
        lambda extra: extra.popitem(),
        lambda extra: extra.setdefault("n", 1),
        lambda extra: extra.update(n=1),
        lambda extra: extra.__ior__({"n": 1}),
    ],
    ids=["del", "clear", "pop", "popitem", "setdefault", "update", "ior"],
)
def test_extra_refuses_every_mutating_method(mutate: Any) -> None:
    actor = Actor.user("u", extra={"k": "v"})
    with pytest.raises(TypeError, match="extra is read-only"):
        mutate(actor.extra)
    assert actor.extra == {"k": "v"}
    assert json.loads(json.dumps(actor.extra)) == {"k": "v"}


def test_a_scope_does_not_change_once_built() -> None:
    actor = Actor.user("u", extra={"list": [1]})
    scope = Scope.build(actor)
    reachable = actor.extra["list"]
    assert isinstance(reachable, list)
    reachable.append("\x00")
    assert scope.json == '{"type":"user","id":"u","list":[1]}'
    # Building again validates again: the change cannot slip into a new payload.
    with pytest.raises(InvalidActorError, match="must not contain NUL"):
        Scope.build(actor)


def test_models_are_frozen_and_hashable() -> None:
    actor = Actor.user("u", extra={"x": [1]})
    with pytest.raises(AttributeError):
        actor.id = "v"  # type: ignore[misc]
    assert hash(actor) == hash(Actor.user("u", extra={"x": [1]}))
    assert actor != Actor.user("u", extra={"x": [2]})
    assert len({Context(source="s"), Context(source="s")}) == 1


def test_scope_is_immutable_and_built_only_by_the_sdk() -> None:
    with pytest.raises(TypeError, match=r"use Scope.build\(\)"):
        Scope()
    scope = Scope.build(Actor.user("usr_42"))
    with pytest.raises(AttributeError, match="immutable"):
        scope.json = "{}"  # type: ignore[misc]
    with pytest.raises(AttributeError, match="immutable"):
        del scope.comment
    assert scope == Scope.from_payload({"type": "user", "id": "usr_42"})
    assert hash(scope) == hash(Scope.build(Actor.user("usr_42")))
    assert repr(scope) == "Scope(actor=Actor(type='user', id=...), context=None)"


def test_string_subclasses_are_stored_as_str() -> None:
    class Name(str):
        __slots__ = ()

    actor = Actor.user(Name("u"), tenant=Name("t"), extra={Name("k"): Name("v")})
    assert type(actor.id) is str
    assert type(actor.tenant) is str
    assert all(type(key) is str and type(value) is str for key, value in actor.extra.items())


# safe_request_id


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("req_01.A-b", "req_01.A-b"),
        ("r" * 64, "r" * 64),
        ("r" * 65, None),
        ("", None),
        (None, None),
        ("a b", None),
        ("a\n", None),
        ("a\x00", None),
        ("é", None),
        ("a/b", None),
    ],
)
def test_safe_request_id(value: str | None, expected: str | None) -> None:
    assert safe_request_id(value) == expected


def test_safe_request_id_max_length() -> None:
    assert safe_request_id("abcd", max_length=4) == "abcd"
    assert safe_request_id("abcd", 3) is None


def test_public_names() -> None:
    for name in auditstream.__all__:
        assert hasattr(auditstream, name), name
    assert set(errors.__all__) <= set(auditstream.__all__) | {"ErrorCode"}


def test_repr_leaves_out_actor_values() -> None:
    # F-060: an application log of repr(scope) gets no actor value (spec/actor.md, privacy rule).
    actor = Actor.user(
        "usr_SECRET",
        tenant="org_SECRET",
        on_behalf_of=Principal("user", "usr_SECRET", extra={"email": "SECRET@example.com"}),
        extra={"email": "SECRET@example.com"},
    )
    context = Context(request_id="req_SECRET", ip="203.0.113.7", user_agent="SECRET/1.0")
    scope = Scope.build(actor, context)
    for text in (repr(scope), repr(actor), repr(context), repr(actor.on_behalf_of)):
        assert "SECRET" not in text, text
        assert "203.0.113.7" not in text, text
    assert repr(actor) == (
        "Actor(type='user', id=..., on_behalf_of=Principal(type='user', id=..., extra=...),"
        " tenant=..., extra=...)"
    )
    assert repr(context) == "Context(request_id=..., ip=..., user_agent=...)"


@pytest.mark.parametrize("extra", [None, {"x": {"SECRET\udc80": 1}}], ids=["value", "key"])
def test_lone_surrogate_error_does_not_chain_the_value(extra: dict[str, Any] | None) -> None:
    # F-060: the message never carries the value (errors.py), and no chained
    # UnicodeEncodeError carries it in its `object`.
    with pytest.raises(InvalidActorError) as caught:
        Actor.user("SECRET\udc80" if extra is None else "usr_42", extra=extra)
    error = caught.value
    assert "SECRET" not in str(error)
    assert error.__cause__ is None
    assert error.__suppress_context__


# Typed constructors (F-066)


@pytest.mark.parametrize("kind", ["user", "api_key", "ai_agent", "service", "system"])
def test_typed_constructors_keep_on_behalf_of_tenant_and_extra(kind: str) -> None:
    # F-066: a constructor that dropped on_behalf_of would record a service acting for a user as
    # the bare service. Checked on the model, the payload and what the engine's reader decodes.
    principal = Principal("user", "usr_1", tenant="t1", extra={"p": 1})
    actor = getattr(Actor, kind)("id_1", on_behalf_of=principal, tenant="t2", extra={"k": "v"})
    assert actor == Actor(kind, "id_1", principal, "t2", {"k": "v"})  # type: ignore[arg-type]
    expected = {
        "type": kind,
        "id": "id_1",
        "onBehalfOf": {"type": "user", "id": "usr_1", "tenant": "t1", "p": 1},
        "tenant": "t2",
        "k": "v",
    }
    assert actor.to_dict() == expected
    decoded = decode_sql("SELECT 1 " + Scope.build(actor).comment)
    assert decoded.actor_source == "comment"
    assert decoded.actor == expected


# transport.encode (F-067)


def test_encode_carries_the_context() -> None:
    # F-067: DESIGN 1.6, encode(actor, context) is the value of the comment, context included.
    actor = Actor.user("usr_1")
    context = Context(request_id="req_1", source="api", extra={"k": "v"})
    encoded = encode(actor, context)
    assert encoded == Scope.build(actor, context).encoded
    assert encoded != encode(actor)
    assert encode(actor, None) == encode(actor)
    decoded = decode_sql(f"SELECT 1 /*auditstream='{encoded}'*/")
    assert decoded.actor_source == "comment"
    assert decoded.actor == {"type": "user", "id": "usr_1"}
    assert decoded.context == {"requestId": "req_1", "source": "api", "k": "v"}


# Nesting limit of extra (F-068)


def nested(container: str, levels: int) -> Any:
    """`levels` objects or lists around a number."""
    value: Any = 0
    for _ in range(levels):
        value = {"k": value} if container == "object" else [value]
    return value


NESTING_PLACEMENTS: dict[str, Any] = {
    "actor": lambda v: Actor.user("u", extra={"n": v}),
    "on-behalf-of": lambda v: Principal("user", "u", extra={"n": v}),
    "context": lambda v: Context(extra={"n": v}),
}


@pytest.mark.parametrize("placement", NESTING_PLACEMENTS)
@pytest.mark.parametrize("container", ["object", "list"])
def test_extra_nesting_is_bounded_by_the_byte_budget(container: str, placement: str) -> None:
    # F-068: deep nesting of objects and lists is refused in every placement, before any
    # serialization. Since F-005 the byte budget does it: each level costs at least two bytes,
    # so 255 levels, which 308-21 accepted on the model, can never fit in 512 bytes.
    build = NESTING_PLACEMENTS[placement]
    build(nested(container, 50))
    with pytest.raises(PayloadTooLargeError, match="longer than 512 UTF-8 bytes"):
        build(nested(container, 255))


def test_deep_object_nesting_is_an_auditstream_error() -> None:
    # F-068: if object levels were not counted, this would end in a RecursionError, which is not
    # an AuditstreamError (a Flask resolver would answer 500 instead of rejecting the actor).
    with pytest.raises(PayloadTooLargeError):
        Actor.user("u", extra={"n": nested("object", 5000)})


# Error classes and scope equality (F-076)

ERROR_CLASS_CASES: list[Any] = [
    pytest.param(lambda: Actor.from_dict([1]), InvalidActorError, id="actor-not-an-object"),
    pytest.param(lambda: Principal.from_dict("x"), InvalidActorError, id="principal-not-object"),
    pytest.param(lambda: Context.from_dict("x"), InvalidContextError, id="context-not-an-object"),
    pytest.param(lambda: Actor("user", "u", tenant=""), InvalidActorError, id="actor-tenant"),
    pytest.param(
        lambda: Principal("user", "u", tenant=""), InvalidActorError, id="principal-tenant"
    ),
    pytest.param(
        lambda: Scope.from_payload({"type": "user", "id": "u", "context": 1}),
        InvalidContextError,
        id="payload-context-not-an-object",
    ),
]


@pytest.mark.parametrize(("make", "error"), ERROR_CLASS_CASES)
def test_model_errors_have_their_documented_class(make: Any, error: type[Exception]) -> None:
    # F-076: DESIGN 1.7. The Flask extension answers InvalidActorError with a 401; another class,
    # such as a TypeError, would be a 500 and slip past code that catches the documented one.
    with pytest.raises(error) as raised:
        make()
    assert type(raised.value) is error
    assert isinstance(raised.value, ValueError)


def test_scopes_of_different_actors_or_contexts_differ() -> None:
    # F-076: scopes compare by their canonical JSON, never all equal.
    alice = Scope.build(Actor.user("a"))
    others = [
        Scope.build(Actor.user("b")),
        Scope.build(Actor.service("a")),
        Scope.build(Actor.user("a", tenant="t")),
        Scope.build(Actor.user("a"), Context(request_id="r")),
    ]
    for other in others:
        assert alice != other
        assert not alice == other  # noqa: SIM201
    assert len({alice, *others}) == 1 + len(others)
    assert alice == Scope.build(Actor.user("a"))
    assert hash(alice) == hash(Scope.build({"type": "user", "id": "a"}))
    assert alice != alice.json


# Reserved extra keys, per object (F-010)

# The nine names that DESIGN 1.2 lists as known keys.
ALL_KNOWN_KEYS = ("type", "id", "onBehalfOf", "tenant", "context", "requestId", "source", "ip")
ALL_KNOWN_KEYS += ("userAgent",)
OWN_KEYS: dict[str, tuple[Any, type[Exception], set[str]]] = {
    # object: (build with extra, error class, the keys the object sets itself)
    "actor": (
        lambda extra: Actor.user("u", extra=extra),
        InvalidActorError,
        {"type", "id", "onBehalfOf", "tenant", "context"},
    ),
    "on-behalf-of": (
        lambda extra: Principal("user", "u", extra=extra),
        InvalidActorError,
        {"type", "id", "tenant", "onBehalfOf"},
    ),
    "context": (
        lambda extra: Context(extra=extra),
        InvalidContextError,
        {"requestId", "source", "ip", "userAgent"},
    ),
}


@pytest.mark.parametrize("key", ALL_KNOWN_KEYS)
@pytest.mark.parametrize("obj", OWN_KEYS)
def test_extra_reserves_only_the_keys_of_its_own_object(obj: str, key: str) -> None:
    # F-010: spec/transport.md "Unknown keys in actor, onBehalfOf, and context MUST remain
    # permitted", as the TypeScript SDK's per-object sets do (transport.ts KNOWN_ACTOR_KEYS,
    # KNOWN_NESTED_ACTOR_KEYS, KNOWN_CONTEXT_KEY_SET). A key known to another object is an
    # unknown key here, so no key is ever written twice in one object.
    build, error, own = OWN_KEYS[obj]
    if key in own:
        with pytest.raises(error, match=f"must not hold the key '{key}'"):
            build({key: "x"})
    else:
        assert build({key: "x"}).to_dict()[key] == "x"


def test_a_context_may_hold_unknown_keys_named_like_actor_keys() -> None:
    # F-010: the reader takes the actor type only from the top level and onBehalfOf.
    payload = {"type": "user", "id": "a", "context": {"type": "service", "id": "s"}}
    scope = Scope.from_payload(payload)
    assert scope.json == '{"type":"user","id":"a","context":{"id":"s","type":"service"}}'
    decoded = decode_sql("SELECT 1 " + scope.comment)
    assert decoded.actor == {"type": "user", "id": "a"}
    assert decoded.context == {"type": "service", "id": "s"}


# Numbers in unknown keys (F-053)

README = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")
FLASK_DOCS = (Path(__file__).resolve().parents[2] / "docs/flask.md").read_text(encoding="utf-8")

SCHEMA_VALID_NUMBERS = [
    pytest.param({"confidence": 0.93}, None, id="fraction-in-actor"),
    pytest.param({"zz": 2**53}, None, id="int-2**53"),
    pytest.param({"zz": -(2**53)}, None, id="int-minus-2**53"),
    pytest.param({"zz": 3.238513939649072e-34}, None, id="tiny-float"),
    pytest.param({}, {"requestId": "r", "score": 0.5}, id="fraction-in-context"),
]


@pytest.mark.parametrize(("unknown", "context"), SCHEMA_VALID_NUMBERS)
def test_numbers_the_spec_permits_but_the_sdk_rejects(
    unknown: dict[str, Any], context: dict[str, Any] | None
) -> None:
    # F-053: these payloads are valid against spec/schemas/actor.schema.json and the TypeScript
    # SDK encodes them; the numbers rule of DESIGN 1.2 rejects them (DESIGN 9.5) and the README
    # says so. A string carries such a value.
    payload: dict[str, Any] = {"type": "user", "id": "u", **unknown}
    if context is not None:
        payload["context"] = context
    error = InvalidActorError if context is None else InvalidContextError
    with pytest.raises(error):
        Scope.from_payload(payload)
    as_strings = {key: str(value) for key, value in unknown.items()}
    Scope.from_payload({"type": "user", "id": "u", **as_strings})


def test_readme_states_the_numbers_rule_for_unknown_keys() -> None:
    # F-053: the rule narrows spec/transport.md ("Unknown keys ... MUST remain permitted"), so the
    # user-facing docs state it.
    section = flat(README.split("\n### Numbers in unknown keys\n", 1)[1].split("\n#", 1)[0])
    for words in (
        "`-9007199254740991` to `9007199254740991`",
        "`1.0` is written `1`",
        "A fraction (`0.93`)",
        "`InvalidActorError`, or `InvalidContextError` in the context",
        "stricter than `spec/transport.md`",
        "as a string",
    ):
        assert words in section, words
    assert "README.md#numbers-in-unknown-keys" in FLASK_DOCS


# Keys named after JavaScript prototype properties (S-015)

PROTOTYPE_KEYS = ["__proto__", "constructor", "prototype"]


@pytest.mark.parametrize("key", PROTOTYPE_KEYS)
def test_prototype_named_keys_round_trip(key: str) -> None:
    # S-015: spec/actor.md ("Forward compatibility and unknown keys") permits any key without
    # U+0000. The TypeScript SDK refuses these three against prototype pollution, a JavaScript
    # concern; the Python SDK follows the spec and keeps them, at every depth.
    principal = Principal("user", "usr_1", extra={key: "p"})
    actor = Actor.ai_agent("agent_1", on_behalf_of=principal, extra={key: {key: [1, "x"]}})
    context = Context(request_id="r", extra={key: "c"})
    encoded = encode(actor, context)
    text = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
    payload = json.loads(text)
    assert payload[key] == {key: [1, "x"]}
    assert payload["onBehalfOf"][key] == "p"
    assert payload["context"][key] == "c"
    scope = Scope.from_payload(payload)
    assert scope.actor == actor
    assert scope.context == context
    assert scope.encoded == encoded
    decoded = decode_sql("SELECT 1 " + scope.comment)
    assert decoded.actor is not None
    assert decoded.actor[key] == {key: [1, "x"]}
    assert decoded.context == {"requestId": "r", key: "c"}


def test_the_value_rules_page_names_the_prototype_keys() -> None:
    # S-015: the page of the value rules of `extra` says the three keys are valid and that the
    # TypeScript SDK refuses them, so such a tag cannot be read there.
    section = flat(README.split("\n### Numbers in unknown keys\n", 1)[1].split("\n#", 1)[0])
    for key in PROTOTYPE_KEYS:
        assert f"`{key}`" in section, key
    for words in (
        "valid keys",
        "`spec/actor.md`",
        "the TypeScript SDK refuses",
        "cannot read",
    ):
        assert words in section, words


def flat(text: str) -> str:
    return " ".join(text.split())


# Order of checks (F-055)


TS_ORDER_CASES: list[Any] = [
    # (payload, code the TypeScript SDK raises): serializeCanonicalPayload checks the shapes of
    # type, id, tenant, onBehalfOf and the context first, then the contents (known actor part,
    # context, actor's unknown keys), then the size. Review of 308-23.
    ({"type": "user", "id": "u", "x": "\x00", "context": 5}, "INVALID_CONTEXT"),
    ({"type": "user", "id": "u", "x": {"y": "\x00"}, "context": "s"}, "INVALID_CONTEXT"),
    ({"type": "user", "id": "x" * 600, "context": 5}, "INVALID_CONTEXT"),
    ({"type": "user", "id": "u", "x": "y" * 600, "context": 5}, "INVALID_CONTEXT"),
    ({"type": "nope", "id": "u", **{f"k{i}": 0 for i in range(200)}}, "INVALID_ACTOR"),
    ({"type": "user", "id": "\x00", "context": 5}, "INVALID_CONTEXT"),
    ({"type": "user", "id": "u", "tenant": "", "context": 5}, "INVALID_ACTOR"),
    ({"type": "user", "id": "u", "onBehalfOf": {"id": "p"}, "context": 5}, "INVALID_ACTOR"),
    ({"type": "user", "id": "u", "context": {"requestId": 1}, "x": "\x00"}, "INVALID_CONTEXT"),
    ({"type": "user", "id": "\x00", "context": {"requestId": "\x00"}}, "INVALID_ACTOR"),
    (
        {
            "type": "user",
            "id": "u",
            "onBehalfOf": {"type": "user", "id": "\x00"},
            "context": {"requestId": "\x00"},
        },
        "INVALID_ACTOR",
    ),
    ({"type": "user", "id": "u", "context": {"requestId": "\x00"}, "x": "\x00"}, "INVALID_CONTEXT"),
    ({"type": "user", "id": "x" * 600, "context": {"requestId": "r"}}, "PAYLOAD_TOO_LARGE"),
]


@pytest.mark.parametrize(("payload", "code"), TS_ORDER_CASES)
def test_f055_checks_follow_the_typescript_order(payload: dict[str, Any], code: str) -> None:
    with pytest.raises(AuditstreamError) as raised:
        Scope.from_payload(payload)
    assert raised.value.code == code


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "nope", "id": "u", "context": 5},
        {"onBehalfOf": None, "context": None},
        {"id": "u", "context": None},
        {"type": "user", "id": "", "context": []},
    ],
    ids=["bad-type-int-context", "null-on-behalf-of-null-context", "no-type", "empty-id"],
)
def test_f055_doubly_invalid_payload_reports_the_actor_first(payload: dict[str, Any]) -> None:
    # F-055: the TypeScript SDK's serializeCanonicalPayload validates the actor, then the context.
    with pytest.raises(InvalidActorError) as raised:
        Scope.from_payload(payload)
    assert raised.value.code == "INVALID_ACTOR"


# Canonical order at every level (F-015)


def test_f015_equal_actors_have_equal_tags() -> None:
    first = Actor.user("u", extra={"meta": {"b": 1, "a": [{"d": 0, "c": 0}]}})
    second = Actor.user("u", extra={"meta": {"a": [{"c": 0, "d": 0}], "b": 1}})
    assert first == second
    assert Scope.build(first).encoded == Scope.build(second).encoded


def test_f015_canonical_bytes_follow_the_spec_at_every_level() -> None:
    # spec/transport.md, "Canonical JSON and base64url encoding": known keys in their fixed
    # order, then unknown keys in lexicographic (UTF-16 code unit) order, nested objects of extra
    # included. Not JSON.stringify's order, which puts integer-like keys first (DESIGN 9.4).
    payload = {
        "😀": 1,
        "10": {"￿": 0, "😀": 0, "9": 0, "10": 0},
        "9": 2,
        "context": {"b": {"z": 0, "1": 0}, "a": 1, "requestId": "r"},
        "onBehalfOf": {"x": {"b": 0, "a": 0}, "2": 0, "id": "p", "type": "user"},
        "id": "u",
        "type": "user",
    }
    expected = (
        '{"type":"user","id":"u","onBehalfOf":{"type":"user","id":"p","2":0,"x":{"a":0,"b":0}},'
        '"context":{"requestId":"r","a":1,"b":{"1":0,"z":0}},'
        '"10":{"10":0,"9":0,"😀":0,"￿":0},"9":2,"😀":1}'
    )
    assert Scope.from_payload(payload).json.encode() == expected.encode()


# Byte budget (F-005)

F005_PEAK_LIMIT = 1_000_000  # bytes; the payload itself is at most 512


@pytest.mark.parametrize(
    "actor",
    [
        pytest.param(lambda: {"type": "user", "id": "x" * 50_000_000}, id="id-50M-chars"),
        pytest.param(lambda: {"type": "user", "id": "a", "x": ["s"] * 1_000_000}, id="list-1M"),
        pytest.param(
            lambda: {"type": "user", "id": "a", "x": dict.fromkeys(map(str, range(10**6)))},
            id="dict-1M",
        ),
        pytest.param(
            lambda: {"type": "user", "id": "a"} | dict.fromkeys(map(str, range(10**6)), 0),
            id="keys-1M",
        ),
        pytest.param(lambda: {"type": "user", "id": "a", "x" * 50_000_000: 0}, id="key-50M-chars"),
    ],
)
@pytest.mark.parametrize("build", [Scope.build, Scope.from_payload], ids=["build", "from-payload"])
def test_f005_oversized_actor_rejected_with_bounded_memory(actor: Any, build: Any) -> None:
    # F-005: the limit is enforced while the value is validated, before any copy, JSON text or
    # UTF-8 encoding that grows with the input.
    import tracemalloc  # noqa: PLC0415

    value = actor()
    tracemalloc.start()
    try:
        with pytest.raises(PayloadTooLargeError):
            build(value)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < F005_PEAK_LIMIT, f"peak extra allocation {peak} bytes before the rejection"


@pytest.mark.parametrize(
    "extra",
    [
        {"x": [0] * 241},
        {"x": [None] * 96},
        {"x": [[]] * 160},
        {"x": {str(key): {} for key in range(61)}},
    ],
    ids=["numbers", "nulls", "lists", "objects"],
)
def test_f005_budget_never_refuses_a_payload_that_fits(extra: dict[str, Any]) -> None:
    # The budget charges each value at most its own JSON bytes, so 512 bytes still fit.
    json_text = Scope.build(Actor.user("u", extra=extra)).json
    assert len(json_text.encode()) <= 512


@pytest.mark.parametrize(
    "unit", ["a", "é", "\n", "😀"], ids=["ascii", "two-bytes", "escaped", "four-bytes"]
)
@pytest.mark.parametrize("placement", ["actor", "on-behalf-of", "context"])
def test_f005_budget_never_refuses_exactly_512_bytes(placement: str, unit: str) -> None:
    # The budget counts code points; UTF-8 and JSON escapes only make the text longer.
    def scope(pad: str) -> Scope:
        extra = {"k": pad}
        if placement == "actor":
            return Scope.build(Actor.user("u", extra=extra))
        if placement == "on-behalf-of":
            return Scope.build(Actor.user("u", on_behalf_of=Principal("user", "p", extra=extra)))
        return Scope.build(Actor.user("u"), Context(extra=extra))

    room = 512 - len(scope("").json.encode())
    count, rest = divmod(room, len(json.dumps(unit, ensure_ascii=False).encode()) - 2)
    assert len(scope(unit * count + "a" * rest).json.encode()) == 512
