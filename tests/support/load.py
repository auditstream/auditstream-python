"""Shared pieces of the concurrency tests (DESIGN 7): one actor per worker, every fourth worker
without a scope, and workers started at once in their own threads."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from auditstream import audit
from tests.support import db


def actor_of(worker: int) -> dict[str, str] | None:
    """One actor per worker; every fourth worker runs without a scope."""
    return None if worker % 4 == 0 else {"type": "user", "id": f"user-{worker}"}


def scope_of(actor: dict[str, str] | None) -> Any:
    """A scope for `actor`, or none; usable with `with` and `async with`."""
    return contextlib.nullcontext() if actor is None else audit.scope(actor)


def full_actor(writer: str) -> dict[str, str]:
    """The whole actor a statement that wrote `writer` must record, not only its `id`."""
    return {"type": "service" if writer.startswith("job-") else "user", "id": writer}


def in_threads(count: int, work: Callable[[int], None]) -> None:
    """Run `work(0)` to `work(count - 1)` at once, each in its own thread; re-raise failures."""
    start = threading.Barrier(count)

    def started(worker: int) -> None:
        start.wait()
        work(worker)

    with ThreadPoolExecutor(max_workers=count) as executor:
        for future in [executor.submit(started, worker) for worker in range(count)]:
            future.result()


def assert_attributed(run: str, expected: int) -> None:
    """Every `note` row of `run` carries its writer's actor, and there are `expected` of them."""
    with db.connect() as conn:
        assert db.misattributed(conn, run, expected, full_actor) == []
