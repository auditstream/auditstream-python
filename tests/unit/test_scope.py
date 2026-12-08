"""The scope API (DESIGN 1.3 and 1.5): one test per rule of `ScopeManager`, nesting, threads
with and without `audit.bind`, asyncio tasks, and `set_config_value`."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import gc
import inspect
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from auditstream import SET_CONFIG_SQL, InvalidActorError, NoActiveScopeError, Scope, audit

ALICE = {"type": "user", "id": "alice"}
BOB = {"type": "user", "id": "bob"}
CAROL = {"type": "user", "id": "carol"}


def actor_id() -> str | None:
    scope = audit.current()
    return None if scope is None else scope.actor.id


def test_with_sets_the_scope_and_restores_it_even_on_error() -> None:
    assert audit.current() is None
    with audit.scope(ALICE, context={"requestId": "r1"}) as scope:
        assert audit.current() is scope
        assert scope == Scope.build(ALICE, {"requestId": "r1"})
    assert audit.current() is None
    with pytest.raises(KeyError), audit.scope(ALICE):
        raise KeyError("x")
    assert audit.current() is None


def test_scope_is_validated_where_it_is_written() -> None:
    with pytest.raises(InvalidActorError):
        audit.scope({"type": "user"})


def test_nested_scope_replaces_the_outer_one_and_restores_it() -> None:
    with audit.scope(ALICE):
        with audit.scope(BOB, context={"source": "job"}) as inner:
            assert actor_id() == "bob"
            assert inner.context is not None
        assert actor_id() == "alice"
        assert audit.current() == Scope.build(ALICE)


def test_async_with() -> None:
    async def main() -> str | None:
        async with audit.scope(ALICE):
            await asyncio.sleep(0)
            return actor_id()

    assert asyncio.run(main()) == "alice"
    assert audit.current() is None


# Rule 1: decorator on a sync function.


def test_decorator_on_a_sync_function_activates_anew_on_each_call() -> None:
    @audit.scope(ALICE)
    def depth(n: int, *, step: int = 1) -> list[str | None]:
        """Doc."""
        return [actor_id()] + (depth(n - step) if n else [])

    assert depth(2) == ["alice"] * 3
    assert depth.__name__ == "depth"
    assert depth.__doc__ == "Doc."
    assert audit.current() is None


async def _coroutine() -> None:
    raise AssertionError("never runs")


def _generator() -> Iterator[int]:
    yield 1


async def _async_generator() -> AsyncIterator[int]:
    yield 1


@pytest.mark.parametrize("make", [_coroutine, _generator, _async_generator])
def test_sync_function_returning_deferred_work_is_rejected(make: Any) -> None:
    returned: list[Any] = []

    @audit.scope(ALICE)
    def work() -> Any:
        returned.append(make())
        return returned[0]

    with pytest.raises(TypeError, match="use `async def`, or `with` inside the function"):
        work()
    if inspect.iscoroutine(returned[0]):
        assert inspect.getcoroutinestate(returned[0]) == inspect.CORO_CLOSED
    if inspect.isgenerator(returned[0]):
        assert inspect.getgeneratorstate(returned[0]) == inspect.GEN_CLOSED
    assert audit.current() is None


def test_generator_functions_cannot_be_decorated() -> None:
    for fn in (_generator, _async_generator):
        with pytest.raises(TypeError, match="never open across a `yield`"):
            audit.scope(ALICE)(fn)


def test_scope_inside_a_generator_must_not_stay_open_across_a_yield() -> None:
    def rows() -> Iterator[str | None]:
        for _ in range(2):
            with audit.scope(BOB):  # the documented use: around the work only
                seen = actor_id()
            yield seen

    def leaky() -> Iterator[None]:
        with audit.scope(BOB):
            yield

    with audit.scope(ALICE):
        assert [(row, actor_id()) for row in rows()] == [("bob", "alice")] * 2
        # Across a `yield` the scope leaks into the consumer, which shares the generator's
        # context: the limitation the TypeError message and the README warn about.
        held = leaky()
        next(held)
        assert actor_id() == "bob"
        held.close()
        assert actor_id() == "alice"


# Rule 2: decorator on an async def; tasks are isolated.


def test_decorator_on_an_async_function_lasts_across_awaits_and_tasks_are_isolated() -> None:
    def make(actor: dict[str, str]) -> Any:
        @audit.scope(actor)
        async def work() -> list[str | None]:
            seen = []
            for _ in range(5):
                seen.append(actor_id())
                await asyncio.sleep(0)
            return seen

        return work

    async def main() -> list[list[str | None]]:
        return list(await asyncio.gather(make(ALICE)(), make(BOB)(), make(ALICE)()))

    assert asyncio.run(main()) == [["alice"] * 5, ["bob"] * 5, ["alice"] * 5]
    assert audit.current() is None


async def _plain() -> str | None:
    await asyncio.sleep(0)
    return actor_id()


# Python 3.11 has no inspect.markcoroutinefunction; the plain async def case runs everywhere.
@pytest.mark.parametrize("marked", [False] + ([True] if sys.version_info >= (3, 12) else []))
def test_decorator_on_a_function_detected_as_coroutine_function(marked: bool) -> None:
    def sync_returning_a_coroutine() -> Any:
        return _plain()

    fn: Any = _plain
    if marked:
        fn = inspect.markcoroutinefunction(sync_returning_a_coroutine)  # type: ignore[attr-defined, unused-ignore]
    assert asyncio.run(audit.scope(ALICE)(fn)()) == "alice"


# Rules 3 and 4: one token per manager, exit in reverse order.


def test_entering_an_active_manager_raises() -> None:
    manager = audit.scope(ALICE)
    with manager, pytest.raises(RuntimeError, match="already active"), manager:
        pass
    assert audit.current() is None
    with manager:  # usable again once it exited
        assert actor_id() == "alice"


def test_exit_out_of_order_raises_and_does_not_reset() -> None:
    outer, inner = audit.scope(ALICE), audit.scope(BOB)
    outer.__enter__()
    inner.__enter__()
    with pytest.raises(RuntimeError, match="reverse order"):
        outer.__exit__(None, None, None)
    assert actor_id() == "bob"
    inner.__exit__(None, None, None)
    outer.__exit__(None, None, None)
    assert audit.current() is None


def test_a_decorated_coroutine_left_misordered_raises_and_restores_its_caller() -> None:
    """308-15 (F-017): the call boundary of `_wrap` unwinds its own token, async too."""

    @audit.scope(BOB)
    async def leaves_a_scope_open() -> None:
        audit.scope(ALICE).__enter__()

    async def caller() -> str | None:
        with audit.scope(CAROL):
            with pytest.raises(RuntimeError, match="reverse order"):
                await leaves_a_scope_open()
            return actor_id()

    assert asyncio.run(caller()) == "carol"


# Threads and bind.


# Python 3.14 `thread_inherit_context` (the default of free-threaded builds,
# `PYTHON_THREAD_INHERIT_CONTEXT=1`): a new thread starts in a copy of the context of the thread
# that started it. CI runs this module with it on too.
INHERIT = bool(getattr(sys.flags, "thread_inherit_context", 0))


def test_threads_run_under_the_scope_of_bind_and_otherwise_under_their_own_context() -> None:
    """Unbound work runs under the context its worker thread started in: no scope by default,
    the scope that was active at its start with `thread_inherit_context` (F-016)."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        with audit.scope(ALICE):
            for_alice = pool.submit(audit.bind(actor_id))  # starts the worker, in alice's scope
            with audit.scope(BOB):
                for_bob = pool.submit(audit.bind(actor_id))
        unbound = pool.submit(actor_id)
        nobody = pool.submit(audit.bind(actor_id))
        results = (for_alice.result(), for_bob.result(), unbound.result(), nobody.result())
    assert results == ("alice", "bob", "alice" if INHERIT else None, None)


INHERITING_WORKER = """
import sys, threading
from auditstream import audit

def actor_id():
    scope = audit.current()
    return None if scope is None else scope.actor.id

seen = {}
nobody = audit.bind(lambda: seen.setdefault("bound", actor_id()))
with audit.scope({"type": "user", "id": "alice"}):
    worker = threading.Thread(target=lambda: (seen.setdefault("unbound", actor_id()), nobody()))
    worker.start()
worker.join()
print(getattr(sys.flags, "thread_inherit_context", 0), seen["unbound"], seen["bound"])
"""


def test_bind_outside_any_scope_runs_with_no_scope_in_a_thread_that_inherited_one() -> None:
    """F-016: `audit.bind` called outside any scope is an explicit "no actor", also in a worker
    thread that inherited a scope (`PYTHON_THREAD_INHERIT_CONTEXT=1`). Before 3.14 the option
    does not exist and the thread inherits nothing."""
    env = {**os.environ, "PYTHON_THREAD_INHERIT_CONTEXT": "1"}
    child = subprocess.run(
        [sys.executable, "-c", INHERITING_WORKER],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    if sys.version_info >= (3, 14):
        assert child.stdout.split() == ["1", "alice", "None"]
    else:
        assert child.stdout.split() == ["0", "None", "None"]


def test_bind_without_a_scope_is_an_explicit_no_actor() -> None:
    nobody = audit.bind(actor_id)
    with audit.scope(ALICE):
        assert nobody() is None
        assert actor_id() == "alice"


def test_bind_an_async_function() -> None:
    async def later() -> str | None:
        await asyncio.sleep(0)
        return actor_id()

    with audit.scope(ALICE):
        bound = audit.bind(later)
    assert asyncio.run(bound()) == "alice"


# set_config_value (DESIGN 1.5).


def test_set_config_value() -> None:
    bob = Scope.build(BOB)
    with audit.scope(ALICE, context={"requestId": "r1"}) as scope:
        assert audit.set_config_value() == scope.json
        assert audit.set_config_value(bob) == bob.json
    assert audit.set_config_value(bob) == '{"type":"user","id":"bob"}'
    with pytest.raises(NoActiveScopeError):
        audit.set_config_value()
    assert SET_CONFIG_SQL == "SELECT pg_catalog.set_config('auditstream.actor', %s, true)"


# F-017 (audit proof): a failed reverse-order exit must not leave its scope in a reused thread.


@pytest.fixture
def kept() -> Iterator[list[Generator[None]]]:
    """Generators a test keeps open across a `yield` (the misuse), fresh for each test. Any left
    is closed at teardown, where its out-of-order exit raises and changes nothing (rule 4)."""
    pages: list[Generator[None]] = []
    yield pages
    for page in pages:
        with contextlib.suppress(RuntimeError):
            page.close()


def _scope_held_across_a_yield(actor: dict[str, str]) -> Generator[None]:
    with audit.scope(actor):  # the documented misuse: held across a `yield`
        yield


def _keep_paginator(
    kept: list[Generator[None]], actor: dict[str, str] = ALICE
) -> Callable[[], None]:
    def job() -> None:
        page = _scope_held_across_a_yield(actor)
        next(page)
        kept.append(page)  # kept alive for the next call

    return job


def _misordered_exits() -> None:
    outer, inner = audit.scope(ALICE), audit.scope(BOB)
    outer.__enter__()
    inner.__enter__()
    outer.__exit__(None, None, None)  # the programming error: rule 4 raises


def _close_kept(kept: list[Generator[None]]) -> str | None:
    """Closes the kept generators where they run; their exit is out of order too."""
    while kept:
        with pytest.raises(RuntimeError, match="reverse order"):
            kept.pop().close()
    return actor_id()


@pytest.mark.parametrize("misuse", ["misordered exits", "kept generator"])
def test_failed_reverse_order_exit_leaves_no_scope_in_a_reused_thread(
    misuse: str, kept: list[Generator[None]]
) -> None:
    """F-017: the bound job's error is reported, then a later unbound job of the same worker
    thread, for anyone, runs with no actor; closing the kept generator later sets none either."""
    buggy = _misordered_exits if misuse == "misordered exits" else _keep_paginator(kept)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(RuntimeError, match="reverse order"):
            pool.submit(audit.bind(buggy)).result()
        later = pool.submit(actor_id).result()
        after_close = pool.submit(_close_kept, kept).result()
    assert (later, after_close) == (None, None)


def test_a_late_misordered_exit_leaves_another_jobs_live_scope_alone(
    kept: list[Generator[None]],
) -> None:
    """F-017 review: a generator kept by a failed job bound under bob holds alice's scope, whose
    token remembers bob. Closing it later, inside carol's job, raises and must leave carol's
    scope current: resetting that token would bring back bob, an actor that already exited."""

    def carol_job() -> list[str | None]:
        seen = [actor_id()]
        with pytest.raises(RuntimeError, match="reverse order"):
            kept.pop().close()
        return [*seen, actor_id()]

    with ThreadPoolExecutor(max_workers=1) as pool:
        with audit.scope(BOB):
            buggy = audit.bind(_keep_paginator(kept))
        with pytest.raises(RuntimeError, match="reverse order"):
            pool.submit(buggy).result()
        with audit.scope(CAROL):
            for_carol = audit.bind(carol_job)
        assert pool.submit(for_carol).result() == ["carol", "carol"]
        assert pool.submit(actor_id).result() is None


@pytest.mark.parametrize("close", ["explicit", "collected"])
def test_a_generator_leaked_unbound_closed_inside_another_jobs_with_leaves_it_alone(
    close: str, kept: list[Generator[None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-017 review round 3: two unbound jobs leak generators, bob's then alice's over it (the
    documented misuse, DESIGN section 9 item 15). A later correct job closes alice's inside its
    own `with audit.scope(carol)`: rule 4 raises and resets nothing, so carol stays carol. A
    reset there would bring back bob: no reset of a manager can tell a leaked scope from a live
    one, which is why only the call boundary of `_wrap` unwinds."""
    unraisable: list[Any] = []
    monkeypatch.setattr(sys, "unraisablehook", unraisable.append)

    def carol_job() -> list[str | None]:
        with audit.scope(CAROL):
            seen = [actor_id()]
            page = kept.pop()
            if close == "explicit":
                with pytest.raises(RuntimeError, match="reverse order"):
                    page.close()
            else:
                del page  # collected: its exit raises in a finalizer, unseen by this job
                gc.collect()
            return [*seen, actor_id()]

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(_keep_paginator(kept, BOB)).result()
        pool.submit(_keep_paginator(kept, ALICE)).result()
        assert pool.submit(carol_job).result() == ["carol", "carol"]
    if close == "collected":
        assert "reverse order" in str(unraisable[0].exc_value)


def test_an_unbound_with_left_misordered_follows_rule_4_and_bind_contains_it(
    kept: list[Generator[None]],
) -> None:
    """DESIGN 1.3 rule 4 and section 9 item 15: a job's own `with` exited out of order raises
    and resets nothing, so its worker keeps the scope left open (see the test above for why a
    manager cannot reset). Submitted through `audit.bind`, the call boundary restores it."""

    def job() -> None:
        with audit.scope(BOB):
            _keep_paginator(kept)()

    leftover = []
    for submit in (job, audit.bind(job)):
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(RuntimeError, match="reverse order"):
                pool.submit(submit).result()
            leftover.append(pool.submit(actor_id).result())
    assert leftover == ["alice", None]


# F-021 (audit proof): rule 1 for a callable object whose `__call__` is `async def`.
# `inspect.iscoroutinefunction(instance)` is False, so the sync wrapper runs it and gets a
# coroutine back: that must raise the `TypeError` of rule 1 (after closing the coroutine).


class _AsyncCallable:
    def __init__(self) -> None:
        self.ran = False

    async def __call__(self) -> str | None:
        self.ran = True
        return actor_id()


@pytest.mark.parametrize("how", ["bind", "decorator"])
def test_f021_async_callable_object_raises_the_documented_type_error(how: str) -> None:
    target = _AsyncCallable()
    with audit.scope(ALICE):
        wrapped = audit.bind(target) if how == "bind" else audit.scope(BOB)(target)
    with pytest.raises(TypeError, match=r"^_AsyncCallable returned coroutine, .*use `async def`"):
        _ = wrapped()  # raises: the wrapper closed the coroutine
    assert target.ran is False
    assert audit.current() is None


# F-023 (item 308-27): DESIGN 1.3, "`asyncio.to_thread` and `loop.run_in_executor` with
# `contextvars.copy_context().run` do [inherit the scope]", and the asyncio paths around it.


def test_f023_to_thread_and_run_in_executor_with_copy_context_carry_the_scope() -> None:
    async def main() -> list[str | None]:
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=1) as pool:
            # Start the worker outside the scope: with `thread_inherit_context` it keeps the
            # context it started in, and the plain call must show that it gets no scope.
            await loop.run_in_executor(pool, actor_id)
            with audit.scope(ALICE):
                in_thread = await asyncio.to_thread(actor_id)
                copied = await loop.run_in_executor(pool, contextvars.copy_context().run, actor_id)
                plain = await loop.run_in_executor(pool, actor_id)
            outside = await asyncio.to_thread(actor_id)
        return [in_thread, copied, plain, outside]

    assert asyncio.run(main()) == ["alice", "alice", None, None]
    assert audit.current() is None


def test_f023_task_group_children_and_cancellation() -> None:
    async def nested() -> str | None:
        with audit.scope(BOB):
            await asyncio.sleep(0)
            return actor_id()

    async def late() -> str | None:
        await asyncio.sleep(0.01)
        return actor_id()

    after_cancel: list[str | None] = []

    async def cancelled() -> None:
        try:
            with audit.scope(ALICE):
                await asyncio.sleep(10)
        finally:  # in the cancelled task itself: the scope has exited
            after_cancel.append(actor_id())

    async def main() -> list[Any]:
        async with asyncio.TaskGroup() as group:
            with audit.scope(ALICE):
                child = group.create_task(_plain())
                inner = group.create_task(nested())
                after = group.create_task(late())  # runs past the block, keeps its copy
        seen: list[Any] = [child.result(), inner.result(), after.result(), actor_id()]
        task = asyncio.create_task(cancelled())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(cancelled(), 0.01)
        seen.append(actor_id())
        return seen + after_cancel

    assert asyncio.run(main()) == ["alice", "bob", "alice", None, None, None, None]
    assert audit.current() is None
