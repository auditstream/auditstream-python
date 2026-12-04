"""The scope API on `contextvars` (DESIGN 1.3 and 1.5): `audit.scope`, `current`, `bind` and
`set_config_value`."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from typing import Any, Final, ParamSpec, TypeVar, cast, final

from auditstream._model import Actor, Context, Scope
from auditstream.errors import NoActiveScopeError

__all__ = ["SET_CONFIG_SQL", "Audit", "ScopeManager", "audit"]

P = ParamSpec("P")
R = TypeVar("R")

_current: ContextVar[Scope | None] = ContextVar("auditstream_scope", default=None)
_open: ContextVar[tuple[_Activation, ...]] = ContextVar("auditstream_open_scopes", default=())
"""The open activations of this context, innermost last (rule 4)."""

SET_CONFIG_SQL: Final = "SELECT pg_catalog.set_config('auditstream.actor', %s, true)"
"""Sets the actor for the current transaction only; pass `audit.set_config_value()` as its
parameter, inside an explicit transaction. It takes precedence over the comment."""


@final
class _Activation:
    """One activation of a scope (a manager's entry, or one call of `_wrap`), with its tokens."""

    __slots__ = ("_open_token", "_scope", "_token")

    def __init__(self, scope: Scope | None) -> None:
        self._scope = scope
        self._open_token = _open.set((*_open.get(), self))
        self._token = _current.set(scope)

    def exit(self) -> None:
        """Rule 4 (DESIGN 1.3), hardened by 308-15 (F-017). Exiting while a scope opened after
        this one is current still raises "scopes must exit in reverse order", but first resets
        to the value before this activation, so the misuse never leaves its scope in a reused
        thread. That reset happens only while this activation is open: one exited, or unwound
        past by an outer exit, was popped from `_open`, and its old value may be an actor that
        exited too, so the live scope is left alone (fail closed: never restore an exited one).
        """
        current = _current.get()
        if current is not self._scope:
            stack = _open.get()
            # Also left alone: a scope set outside any activation (Flask's), current above them.
            if self not in stack or stack[-1]._scope is not current:
                raise RuntimeError("scopes must exit in reverse order")
        _current.reset(self._token)
        _open.reset(self._open_token)
        if current is not self._scope:
            raise RuntimeError("scopes must exit in reverse order")


def _deferred(value: object) -> bool:
    return inspect.isawaitable(value) or inspect.isgenerator(value) or inspect.isasyncgen(value)


def _wrap(scope: Scope | None, fn: Callable[P, R]) -> Callable[P, R]:
    """`fn`, run under `scope` on each call (rules 1 and 2 of DESIGN 1.3)."""
    if inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
        # A generator runs in its consumer's context (no per-generator context before PEP 568):
        # a scope held open across a `yield` would set the consumer's actor.
        raise TypeError(
            "a scope cannot decorate a generator function: use `with` inside the generator, "
            "around the work only, never open across a `yield`"
        )
    if inspect.iscoroutinefunction(fn):
        run = cast(Callable[P, Any], fn)

        @functools.wraps(fn)
        async def run_async(*args: P.args, **kwargs: P.kwargs) -> Any:
            activation = _Activation(scope)
            try:
                return await run(*args, **kwargs)
            finally:
                activation.exit()

        return cast(Callable[P, R], run_async)

    @functools.wraps(fn)
    def run_sync(*args: P.args, **kwargs: P.kwargs) -> R:
        activation = _Activation(scope)
        try:
            result = fn(*args, **kwargs)
        finally:
            activation.exit()
        if _deferred(result):
            if inspect.iscoroutine(result) or inspect.isgenerator(result):
                result.close()
            # A callable object has no `__qualname__` of its own (F-021): name its class.
            name = getattr(fn, "__qualname__", type(fn).__qualname__)
            raise TypeError(
                f"{name} returned {type(result).__name__}, which would run "
                "outside the scope: use `async def`, or `with` inside the function"
            )
        return result

    return run_sync


@final
class ScopeManager:
    """An active scope for a `with` or `async with` block, or for each call of a decorated
    function.

    Work deferred past the block or the call (lazy iterators, callbacks, futures, threads) runs
    under the scope current where it runs, not this one, and that may be another request's: use
    `audit.bind`, or `with` inside that work. Three cases:

    - A thread runs under the context it started in: empty by default, but with Python 3.14
      `thread_inherit_context` (the default of free-threaded builds) a copy of its starter's, kept
      for its life. An executor's worker started in alice's scope runs every unbound job as
      alice: submit `audit.bind(fn)`.
    - Generator cleanup (`finally`, `with` exits) runs under the scope current where the
      generator is closed or collected: close it inside the scope (`contextlib.closing`).
    - A psycopg pool's workers keep the context the pool was opened in, and run `configure`
      there: open the pool at startup, outside any scope.

    Inside a generator (sync or async), never keep a scope open across a `yield`: the generator
    shares its consumer's context, so the consumer's statements would carry the generator's
    actor. An instance is not meant to be shared between threads or tasks, nor entered again
    while one of its decorated calls runs (rule 4 compares by identity); the decorator form is
    safe across threads, as each call activates anew.

    Exiting while a scope opened after this one is still active raises
    `RuntimeError("scopes must exit in reverse order")` after resetting to the scope current
    before this one, which drops the scopes left open above it, so the misuse leaves none behind
    in a reused thread. A late exit of a scope already dropped that way (a kept generator closed
    later) raises and changes nothing: the scope before it may have exited too. The same holds
    for each call of a decorated or bound function.
    """

    __slots__ = ("_activation", "_scope")

    def __init__(self, scope: Scope) -> None:
        self._scope = scope
        self._activation: _Activation | None = None

    def __enter__(self) -> Scope:
        if self._activation is not None:
            raise RuntimeError("this scope is already active; create a new one to nest it")
        self._activation = _Activation(self._scope)
        return self._scope

    def __exit__(self, *exc_info: object) -> None:
        activation, self._activation = self._activation, None  # spent, even when exit raises
        if activation is None:
            raise RuntimeError("this scope is not active")
        activation.exit()

    async def __aenter__(self) -> Scope:
        return self.__enter__()

    async def __aexit__(self, *exc_info: object) -> None:
        self.__exit__()

    # One signature covers sync and async functions: for an `async def`, R is its coroutine type.
    def __call__(self, fn: Callable[P, R]) -> Callable[P, R]:
        return _wrap(self._scope, fn)


@final
class Audit:
    """The scope API. Use the `audit` instance."""

    __slots__ = ()

    def scope(
        self,
        actor: Actor | Mapping[str, object],
        *,
        context: Context | Mapping[str, object] | None = None,
    ) -> ScopeManager:
        """A scope for `actor`, validated now: raises `InvalidActorError`,
        `InvalidContextError` or `PayloadTooLargeError` here, not at the first query. A nested
        scope replaces the outer one until it exits; it does not merge with it."""
        return ScopeManager(Scope.build(actor, context))

    def current(self) -> Scope | None:
        """The active scope, or `None` outside any scope."""
        return _current.get()

    def bind(self, fn: Callable[P, R]) -> Callable[P, R]:
        """`fn`, to run later (in a thread, a callback) under the scope active now, which may be
        `None`, an explicit "no actor", whatever scope the thread that runs it inherited (Python
        3.14 `thread_inherit_context`). Required for executor work."""
        return _wrap(_current.get(), fn)

    def set_config_value(self, scope: Scope | None = None) -> str:
        """The parameter of `SET_CONFIG_SQL`: the canonical JSON of `scope`, or of the active
        scope. Raises `NoActiveScopeError` when there is none."""
        if scope is None:
            scope = _current.get()
            if scope is None:
                raise NoActiveScopeError("set_config_value needs a scope and none is active")
        return scope.json


audit: Final = Audit()
"""The entry point of the scope API."""
