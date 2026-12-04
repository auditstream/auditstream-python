"""The Flask application that `tests/integration/test_flask_concurrency.py` serves with real
gunicorn workers: `gunicorn 'tests.support.gunicorn_app:create_app()'`, from the repository root.

Its views write `note` rows through Flask-SQLAlchemy, on one engine with a pool of 4 and no
overflow, instrumented by `Auditstream(..., sqlalchemy=db)`. Each row holds the run and the
writer its request expects (the `X-Test-Actor` header, or NULL without one), written by the same
statement, so the test can check every row against its own request.

- `?kind=plain`: one write in the session, then a check that no tagged statement is prepared.
- `?kind=sleep`: `pg_sleep` and a sleep in the worker while the session holds its pooled
  connection, then a write: other requests wait for the pool meanwhile.
- `?kind=stream`: three writes, one per chunk of a streamed response, sent through the engine
  while the server iterates the response, without `stream_with_context`.

`POST /async-notes/<run>` is an async view (`flask[async]`, run by asgiref), served only by the
`sync` and `gthread` workers: docs/flask.md says async views are not supported under gevent.
`?how=sync` writes with the sync driver inside the coroutine, `?how=to_thread` in
`asyncio.to_thread`, which copies the context.

Each response has an `X-In-Flight` header: how many requests the worker process was handling at
once when its view ended, so the test can tell that requests did overlap. `/info` names the wait
functions of the drivers. Under gevent, psycopg2 gets `psycogreen`'s wait callback (the docs ask
for it); psycopg 3 picks a wait function that yields to the hub by itself when it is imported
after the monkey patching, which the gevent worker does before it loads this application.

Environment: `AUDITSTREAM_TEST_DSN`, `AUDITSTREAM_TEST_DRIVER` (`psycopg` or `psycopg2`) and
`AUDITSTREAM_TEST_WORKER` (gunicorn's worker class).
"""

from __future__ import annotations

import asyncio
import os
import random
import threading
import time
from collections.abc import Iterator
from typing import Any

from flask import Flask, Response, request
from flask_sqlalchemy import SQLAlchemy
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import insert, text

from auditstream.flask import Auditstream
from tests.support.drivers import PREPARED_TAGS
from tests.support.orm import note

ACTOR = "X-Test-Actor"
CHUNKS = 3

_lock = threading.Lock()  # gevent's lock under gevent: this module is imported after patching
_in_flight = 0


def header_actor(req: Any) -> dict[str, str] | None:
    writer = req.headers.get(ACTOR)
    return None if writer is None else {"type": "user", "id": writer}


def _wait_functions(driver: str) -> dict[str, str | None]:
    if driver == "psycopg":
        import psycopg.waiting  # noqa: PLC0415

        return {"psycopg": psycopg.waiting.wait.__name__}
    import psycopg2.extensions  # noqa: PLC0415

    callback = psycopg2.extensions.get_wait_callback()
    return {"psycopg2": None if callback is None else callback.__module__}


def create_app() -> Flask:  # noqa: PLR0915
    driver = os.environ["AUDITSTREAM_TEST_DRIVER"]
    if os.environ["AUDITSTREAM_TEST_WORKER"] == "gevent" and driver == "psycopg2":
        from psycogreen.gevent import patch_psycopg  # noqa: PLC0415

        patch_psycopg()

    app = Flask(__name__)
    connect_args: dict[str, Any] = conninfo_to_dict(os.environ["AUDITSTREAM_TEST_DSN"])
    if driver == "psycopg":
        connect_args["prepare_threshold"] = 0  # a tagged statement must still never be prepared
    app.config |= {
        "SQLALCHEMY_DATABASE_URI": f"postgresql+{driver}://",
        "SQLALCHEMY_ENGINE_OPTIONS": {
            "connect_args": connect_args,
            "pool_size": 4,
            "max_overflow": 0,
            "pool_timeout": 60,
        },
    }
    db = SQLAlchemy()
    db.init_app(app)

    @app.before_request
    def enter() -> None:
        global _in_flight  # noqa: PLW0603
        with _lock:
            _in_flight += 1

    @app.after_request
    def report(response: Response) -> Response:
        with _lock:
            response.headers["X-In-Flight"] = str(_in_flight)
        return response

    @app.teardown_request
    def leave(_error: BaseException | None) -> None:
        global _in_flight  # noqa: PLW0603
        with _lock:
            _in_flight -= 1

    Auditstream(app, actor=header_actor, sqlalchemy=db)

    @app.get("/info")
    def info() -> dict[str, str | None]:
        return _wait_functions(driver)

    @app.post("/notes/<run>")
    def create(run: str) -> Any:
        writer = request.headers.get(ACTOR)
        kind = request.args["kind"]
        if kind == "stream":
            engine = db.engine

            def chunks() -> Iterator[str]:
                for i in range(CHUNKS):
                    with engine.begin() as connection:
                        connection.execute(
                            insert(note).values(run=run, writer=writer, body=f"chunk {i}")
                        )
                    time.sleep(random.uniform(0, 0.002))
                    yield f"{i},"

            return chunks()
        if kind == "sleep":
            db.session.execute(text("SELECT pg_sleep(:s)"), {"s": random.uniform(0, 0.004)})
            time.sleep(random.uniform(0, 0.002))
        db.session.execute(insert(note).values(run=run, writer=writer, body=kind))
        prepared = db.session.execute(text(PREPARED_TAGS)).all()
        if prepared != [(0,)]:
            raise AssertionError(f"tagged statements prepared on the server: {prepared}")
        db.session.commit()
        return "created"

    @app.post("/async-notes/<run>")
    async def create_async(run: str) -> Any:
        writer = request.headers.get(ACTOR)
        how = request.args["how"]
        engine = db.engine

        def write() -> None:
            with engine.begin() as connection:
                connection.execute(insert(note).values(run=run, writer=writer, body=how))

        if how == "to_thread":
            await asyncio.to_thread(write)
        else:
            await asyncio.sleep(random.uniform(0, 0.002))
            write()
        return "created"

    return app
