"""The Flask extension under real gunicorn workers and concurrent load (DESIGN 6 and 7).

Gunicorn serves `tests/support/gunicorn_app.py` on 127.0.0.1, with two worker processes of
each class: `sync` (one request at a time), `gthread --threads 16` (threads reused from request
to request) and `gevent` (one greenlet per request), on psycopg 3 and on psycopg2 (with
`psycogreen` under gevent). A `ThreadPoolExecutor(64)` sends 1,000 requests, each with its own
`X-Test-Actor`; one in ten has none and must record NULL. The views write through
Flask-SQLAlchemy, on a pool of 4 per worker: some hold their pooled connection while they sleep,
some stream their writes after the view returned. No row may carry another request's actor
(`db.misattributed`), which is what GHSA-48fr-5748-rm6m and GHSA-8x7w-74gw-268h of the
TypeScript SDK got wrong; the views check that no tagged statement is prepared on the server.

Requests must overlap in the `gthread` and `gevent` workers, and never in `sync` ones: the
`X-In-Flight` header of each response says how many requests its worker handled at that moment.

An async view (`flask[async]`) takes 200 requests from 32 clients under the `sync` and `gthread`
workers, half writing with the sync driver inside the coroutine, half in `asyncio.to_thread`
(audit finding F-041). Not under gevent, where asgiref hangs or fails with or without the
extension: docs/flask.md says async views are not supported there.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.support import db
from tests.support.db import Database
from tests.support.drivers import DRIVERS
from tests.support.load import full_actor

pytestmark = pytest.mark.usefixtures("sqlalchemy_line")

ROOT = Path(__file__).resolve().parents[2]
REQUESTS = 1000
CLIENTS = 64
WORKERS = 2
KINDS = ("plain", "sleep", "stream")
STREAM_ROWS = 3
WORKER_ARGS = {
    "sync": ["--worker-class", "sync"],
    "gthread": ["--worker-class", "gthread", "--threads", "16"],
    "gevent": ["--worker-class", "gevent"],
}
STARTUP = 60.0


def call(
    port: int, method: str, url: str, headers: dict[str, str], timeout: float = 60
) -> tuple[int, str, int]:
    """`(status, body, X-In-Flight)` of one request on its own connection."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, url, headers=headers)
        response = conn.getresponse()
        body = response.read().decode()
        return response.status, body, int(response.headers.get("X-In-Flight", "0"))
    finally:
        conn.close()


@contextmanager
def gunicorn(worker: str, driver: str, database: Database) -> Iterator[int]:
    """A gunicorn server of `worker` workers on `driver`; yields its port. Its log must hold no
    error when it stops.

    It listens on a socket the test binds first, on a free port of 127.0.0.1, and hands over
    (`fd://`), so no port is picked and then lost to a race. Not a Unix socket (DESIGN 7):
    sandboxes such as the gate's refuse to create them.
    """
    with (
        tempfile.TemporaryDirectory(prefix="gunicorn-") as tmp,
        socket.create_server(("127.0.0.1", 0)) as listener,
    ):
        log = Path(tmp, "gunicorn.log")
        port = listener.getsockname()[1]
        command = [
            sys.executable,
            "-m",
            "gunicorn",
            *WORKER_ARGS[worker],
            "--workers",
            str(WORKERS),
            "--bind",
            f"fd://{listener.fileno()}",
            "--chdir",
            str(ROOT),
            "--timeout",
            "120",
            "--graceful-timeout",
            "10",
            "--error-logfile",
            str(log),
            "tests.support.gunicorn_app:create_app()",
        ]
        child_env = os.environ | {
            "AUDITSTREAM_TEST_DSN": database.dsn,
            "AUDITSTREAM_TEST_DRIVER": driver,
            "AUDITSTREAM_TEST_WORKER": worker,
        }
        server = subprocess.Popen(command, env=child_env, cwd=ROOT, pass_fds=[listener.fileno()])
        try:
            wait_until_ready(server, port, log)
            yield port
        finally:
            server.terminate()
            try:
                server.wait(30)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
        text = log.read_text() if log.exists() else ""
        assert server.returncode == 0, f"gunicorn exited with {server.returncode}:\n{text}"
        assert "Traceback" not in text, text
        assert "Error handling request" not in text, text


def wait_until_ready(server: subprocess.Popen[bytes], port: int, log: Path) -> None:
    deadline = time.monotonic() + STARTUP
    while time.monotonic() < deadline:
        if server.poll() is not None:
            break
        try:
            # The listening socket is the test's: connecting succeeds even when no server is
            # left to answer, so a short timeout lets a server that exited be noticed soon.
            status, _, _ = call(port, "GET", "/info", {}, timeout=1)
        except OSError:
            pass
        else:
            if status == 200:
                return
        time.sleep(0.1)
    text = log.read_text() if log.exists() else ""
    pytest.fail(f"gunicorn did not answer on port {port} within {STARTUP}s:\n{text}")


def writer_of(request: int) -> str | None:
    """Each request has its own actor; one in ten has none."""
    return None if request % 10 == 0 else f"req-{request}"


def kind_of(request: int) -> str:
    return KINDS[request % 7 % len(KINDS)]


def expected_rows() -> int:
    return sum(STREAM_ROWS if kind_of(i) == "stream" else 1 for i in range(REQUESTS))


@pytest.mark.parametrize("driver", DRIVERS)
@pytest.mark.parametrize("worker", list(WORKER_ARGS))
def test_concurrent_requests_record_their_own_actor(
    database: Database, worker: str, driver: str
) -> None:
    run = str(uuid.uuid4())
    with gunicorn(worker, driver, database) as port:
        status, info, _ = call(port, "GET", "/info", {})
        assert status == 200, info
        if worker == "gevent":
            # psycopg 3 leaves its C wait function, which would block the hub, for one on the
            # patched select module; psycopg2 needs psycogreen's wait callback.
            waits = {"psycopg": {"wait_poll", "wait_select", "wait_selector"}}
            waits["psycopg2"] = {"psycogreen.gevent"}
            assert json.loads(info)[driver] in waits[driver], info

        def send(request: int) -> tuple[int, str, int]:
            writer = writer_of(request)
            headers = {} if writer is None else {"X-Test-Actor": writer}
            return call(port, "POST", f"/notes/{run}?kind={kind_of(request)}", headers)

        with ThreadPoolExecutor(CLIENTS) as executor:
            responses = list(executor.map(send, range(REQUESTS)))

    for request, (status, body, _) in enumerate(responses):
        want = "0,1,2," if kind_of(request) == "stream" else "created"
        assert (status, body) == (200, want), f"request {request}"
    in_flight = max(count for _, _, count in responses)
    if worker == "sync":
        assert in_flight == 1
    else:
        assert in_flight > 1, "no two requests overlapped in a worker"
    with db.connect() as conn:
        problems = db.misattributed(conn, run, expected_rows(), full_actor)
    assert problems == []


ASYNC_REQUESTS = 200
ASYNC_CLIENTS = 32
ASYNC_WORKERS = ("sync", "gthread")


def async_how(request: int) -> str:
    return ("sync", "to_thread")[request % 2]


@pytest.mark.parametrize("driver", DRIVERS)
@pytest.mark.parametrize("worker", ASYNC_WORKERS)
def test_async_views_record_their_own_actor(database: Database, worker: str, driver: str) -> None:
    run = str(uuid.uuid4())
    with gunicorn(worker, driver, database) as port:

        def send(request: int) -> tuple[int, str, int]:
            writer = writer_of(request)
            headers = {} if writer is None else {"X-Test-Actor": writer}
            url = f"/async-notes/{run}?how={async_how(request)}"
            return call(port, "POST", url, headers, timeout=30)

        with ThreadPoolExecutor(ASYNC_CLIENTS) as executor:
            responses = list(executor.map(send, range(ASYNC_REQUESTS)))

    for request, (status, body, _) in enumerate(responses):
        assert (status, body) == (200, "created"), f"request {request}"
    with db.connect() as conn:
        problems = db.misattributed(conn, run, ASYNC_REQUESTS, full_actor)
    assert problems == []
