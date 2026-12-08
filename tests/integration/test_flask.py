"""The Flask extension against the database, with Flask's test client (DESIGN 6 and 7): what each
request writes through an audited psycopg 3 or psycopg2 connection is recorded with that
request's actor, or with none, also from an error handler, while a response streams, from
async views (psycopg 3 sync and async, psycopg2), and through Flask-SQLAlchemy sessions.

Every write commits on its own connection, so the checks read committed rows of the test's
`run` from another connection, which works through PgBouncer in transaction mode too.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from flask import Blueprint, Flask, Request, copy_current_request_context, g, stream_with_context
from flask import request as flask_request
from flask_sqlalchemy import SQLAlchemy
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import insert, text

from auditstream import audit
from auditstream.flask import Auditstream
from auditstream.psycopg import AsyncAuditConnection
from tests.support import db
from tests.support.db import Database
from tests.support.drivers import DRIVERS, PREPARED_TAGS, connect
from tests.support.orm import note

pytestmark = pytest.mark.usefixtures("sqlalchemy_line")

ACTOR = "X-Test-Actor"


def user(writer: str) -> dict[str, str]:
    return {"type": "user", "id": writer}


def header_actor(req: Request) -> dict[str, str] | None:
    writer = req.headers.get(ACTOR)
    return None if writer is None else user(writer)


def as_(writer: str) -> dict[str, str]:
    return {ACTOR: writer}


@pytest.fixture(params=DRIVERS)
def app(request: pytest.FixtureRequest, database: Database) -> Flask:
    """An app whose views write `note` rows of the run named in the URL; the expected writer
    is the request's actor header, written by the same statement."""
    driver = request.param
    app = Flask(__name__)
    app.config["DRIVER"] = driver

    def write(run: str, body: str, writer: str | None = None) -> None:
        conn = connect(driver, database.dsn)
        try:
            db.rows(
                conn,
                "INSERT INTO note (run, writer, body) VALUES (%s, %s, %s) RETURNING id",
                (run, writer or flask_request.headers.get(ACTOR), body),
            )
            assert db.rows(conn, PREPARED_TAGS) == [(0,)]
            conn.commit()
        finally:
            conn.close()

    @app.post("/notes/<run>")
    def create(run: str) -> str:
        write(run, "view")
        return "created"

    @app.post("/fail/<run>")
    def fail(run: str) -> str:
        raise LookupError(run)

    @app.errorhandler(LookupError)
    def handle(error: LookupError) -> tuple[str, int]:
        write(error.args[0], "error handler")
        return "failed", 409

    @app.post("/stream/<run>")
    def stream(run: str) -> Any:
        # Without stream_with_context the request is gone while the response streams.
        writer = flask_request.headers.get(ACTOR)

        def chunks() -> Iterator[str]:
            for i in range(3):
                write(run, f"chunk {i}", writer)
                yield f"{i},"

        return stream_with_context(chunks()) if "context" in flask_request.args else chunks()

    async def write_async(run: str, body: str) -> None:
        conn = await AsyncAuditConnection.connect(database.dsn, prepare_threshold=0)
        try:
            cur = await conn.execute(
                "INSERT INTO note (run, writer, body) VALUES (%s, %s, %s) RETURNING id",
                (run, flask_request.headers.get(ACTOR), body),
            )
            await cur.fetchall()
            cur = await conn.execute(PREPARED_TAGS)
            assert await cur.fetchall() == [(0,)]
            await conn.commit()
        finally:
            await conn.close()

    @app.post("/async/<run>")
    async def create_async(run: str) -> str:
        write(run, "async view")
        if driver == "psycopg":
            # Two tasks at once, each with a copy of the request's context.
            await asyncio.gather(write_async(run, "task 1"), write_async(run, "task 2"))
        return "created"

    ext = Auditstream(app, actor=header_actor, required=True)

    @app.post("/open/<run>")
    @ext.exempt
    def open_view(run: str) -> str:
        write(run, "exempt")
        return "created"

    return app


@pytest.fixture
def run() -> str:
    return str(uuid.uuid4())


def assert_attributed(run: str, expected: int) -> None:
    with db.connect() as conn:
        assert db.misattributed(conn, run, expected, user) == []


def test_each_request_writes_with_its_own_actor(app: Flask, run: str) -> None:
    client = app.test_client()
    for writer in ("alice", "bob", "alice", "carol"):
        assert client.post(f"/notes/{run}", headers=as_(writer)).status_code == 200
    # Without an actor: denied before the view, or, on an exempt view, recorded with none.
    assert client.post(f"/notes/{run}").status_code == 401
    assert client.post(f"/open/{run}").status_code == 200
    assert client.post(f"/open/{run}", headers=as_("dave")).status_code == 200
    assert_attributed(run, 6)


def test_an_error_handler_writes_with_the_actor_of_the_request(app: Flask, run: str) -> None:
    client = app.test_client()
    assert client.post(f"/fail/{run}", headers=as_("alice")).status_code == 409
    assert client.post(f"/fail/{run}", headers=as_("bob")).status_code == 409
    assert_attributed(run, 2)


@pytest.mark.parametrize("query", ["", "?context"])
def test_streamed_writes_carry_the_actor_of_their_request(app: Flask, run: str, query: str) -> None:
    client = app.test_client()
    alice = client.post(f"/stream/{run}{query}", headers=as_("alice"), buffered=False)
    bob = client.post(f"/stream/{run}{query}", headers=as_("bob"), buffered=False)
    # Interleaved: each step of a response runs in the context of its own request.
    for a, b in zip(alice.response, bob.response, strict=True):
        assert a == b
    alice.close()
    bob.close()
    assert_attributed(run, 6)


def test_async_views_write_with_the_actor_of_the_request(app: Flask, run: str) -> None:
    client = app.test_client()
    for writer in ("alice", "bob"):
        assert client.post(f"/async/{run}", headers=as_(writer)).status_code == 200
    assert client.post(f"/async/{run}").status_code == 401
    per_request = 3 if app.config["DRIVER"] == "psycopg" else 1
    assert_attributed(run, 2 * per_request)


@pytest.fixture(params=DRIVERS)
def sqlalchemy_app(request: pytest.FixtureRequest, database: Database) -> Iterator[Flask]:
    """A Flask-SQLAlchemy app with a default engine and a second bind, each with a pool of one
    connection that every request reuses; a view writes through the session on each."""
    driver = request.param
    app = Flask(__name__)
    connect_args: dict[str, Any] = conninfo_to_dict(database.dsn)
    if driver == "psycopg":
        connect_args["prepare_threshold"] = 0
    options = {"connect_args": connect_args, "pool_size": 1, "max_overflow": 0}
    app.config |= {
        "SQLALCHEMY_DATABASE_URI": f"postgresql+{driver}://",
        "SQLALCHEMY_BINDS": {"other": {"url": f"postgresql+{driver}://", **options}},
        "SQLALCHEMY_ENGINE_OPTIONS": options,
    }
    db = SQLAlchemy()
    db.init_app(app)
    Auditstream(app, actor=header_actor, sqlalchemy=db)

    @app.post("/notes/<run>")
    def create(run: str) -> str:
        writer = flask_request.headers.get(ACTOR)
        for bind in (None, "other"):
            db.session.execute(
                insert(note).values(run=run, writer=writer, body=f"bind {bind}"),
                bind_arguments={"bind": db.engines[bind]},
            )
            prepared = db.session.execute(
                text(PREPARED_TAGS), bind_arguments={"bind": db.engines[bind]}
            )
            assert prepared.all() == [(0,)]
        db.session.commit()
        return "created"

    yield app
    with app.app_context():
        for engine in db.engines.values():
            engine.dispose()


def test_flask_sqlalchemy_sessions_write_with_the_actor_of_the_request(
    sqlalchemy_app: Flask, run: str
) -> None:
    client = sqlalchemy_app.test_client()
    # The same pooled connection of each engine serves every request in turn.
    for writer in ("alice", "bob", None, "alice"):
        headers = {} if writer is None else as_(writer)
        assert client.post(f"/notes/{run}", headers=headers).status_code == 200
    assert_attributed(run, 8)


@pytest.mark.parametrize("driver", DRIVERS)
def test_f036_a_copied_nested_context_in_a_thread_keeps_the_request_actor(
    database: Database, run: str, driver: str
) -> None:
    """F-036 (audit proof): a view as alice pushes a request context by hand for mallory, hands
    work to a thread with `copy_current_request_context(audit.bind(fn))`, then writes again as
    alice. All three rows must carry the actor of their writer."""

    app = Flask(__name__)
    errors: list[str] = []

    def write(body: str, writer: str) -> None:
        conn = connect(driver, database.dsn)
        try:
            db.rows(
                conn,
                "INSERT INTO note (run, writer, body) VALUES (%s, %s, %s) RETURNING id",
                (run, writer, body),
            )
            assert db.rows(conn, PREPARED_TAGS) == [(0,)]
            conn.commit()
        finally:
            conn.close()

    @app.post("/nested")
    def nested() -> str:
        write("before", "alice")
        with app.test_request_context("/", headers=as_("mallory")):
            app.preprocess_request()
            task = copy_current_request_context(audit.bind(lambda: write("thread", "mallory")))

            def target() -> None:
                try:
                    task()
                except Exception as error:  # recorded for the assertion
                    errors.append(type(error).__name__)

            thread = threading.Thread(target=target)
            thread.start()
            thread.join()
        write("after", "alice")
        return "ok"

    Auditstream(app, actor=header_actor)
    assert app.test_client().post("/nested", headers=as_("alice")).status_code == 200
    with db.connect() as conn:
        assert (db.misattributed(conn, run, 3, user), errors) == ([], [])


@pytest.fixture(params=DRIVERS)
def blueprint_auth_app(request: pytest.FixtureRequest, database: Database) -> Iterator[Flask]:
    """F-062 (audit proof): a Flask-SQLAlchemy app that authenticates in a blueprint
    `before_request` hook (`g.user` from a header), with a resolver reading `g.user`, and the
    default `required=False`."""
    driver = request.param
    app = Flask(__name__)
    connect_args: dict[str, Any] = conninfo_to_dict(database.dsn)
    if driver == "psycopg":
        connect_args["prepare_threshold"] = 0
    app.config |= {
        "SQLALCHEMY_DATABASE_URI": f"postgresql+{driver}://",
        "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": connect_args},
    }
    sqla = SQLAlchemy()
    sqla.init_app(app)

    bp = Blueprint("api", __name__)

    @bp.before_request
    def load_user() -> None:
        g.user = flask_request.headers.get(ACTOR)

    @bp.post("/notes/<run>")
    def create(run: str) -> str:
        sqla.session.execute(insert(note).values(run=run, writer=g.user, body="blueprint"))
        sqla.session.commit()
        return "created"

    app.register_blueprint(bp, url_prefix="/api")

    def g_user_actor(_req: Request) -> dict[str, str] | None:
        writer = g.get("user")
        return None if writer is None else user(writer)

    # Initialized after the authentication (the blueprint and its hook), as docs/flask.md asks.
    Auditstream(app, actor=g_user_actor, sqlalchemy=sqla)

    yield app
    with app.app_context():
        for engine in sqla.engines.values():
            engine.dispose()


def test_f062_blueprint_authentication_hook_gives_the_actor(
    blueprint_auth_app: Flask, run: str
) -> None:
    client = blueprint_auth_app.test_client()
    for writer in ("alice", "bob"):
        assert client.post(f"/api/notes/{run}", headers=as_(writer)).status_code == 200
    # Each row's writer is the user the blueprint hook loaded; its actor must be that user.
    assert_attributed(run, 2)
