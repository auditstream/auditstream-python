"""The Flask extension against the database, with Flask's test client (DESIGN 6 and 7): what each
request writes through an audited psycopg 3 or psycopg2 connection is recorded with that
request's actor, or with none, also from an error handler and while a response streams.

Every write commits on its own connection, so the checks read committed rows of the test's
`run` from another connection, which works through PgBouncer in transaction mode too.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from flask import Flask, Request, stream_with_context
from flask import request as flask_request

from auditstream.flask import Auditstream
from tests.support import db
from tests.support.db import Database
from tests.support.drivers import DRIVERS, PREPARED_TAGS, connect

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
