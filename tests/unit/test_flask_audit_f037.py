"""Audit proof F-037: work run through Flask's `copy_current_request_context`, in a thread or a
gevent greenlet (the pattern Flask documents for greenlets, flask/ctx.py), sees the request
(`flask.request`) but not its actor, and docs/flask.md does not say so.

The behavior tests pin what the SDK does: no actor, fail closed, and `audit.bind` gives it. The
docs tests failed on the base (item 308-24): docs/flask.md gave hand-off advice for threads only,
and the `auditstream.flask` docstring did not name `copy_current_request_context`."""

from __future__ import annotations

import pathlib
import threading
from typing import Any

from flask import Flask, Request, copy_current_request_context, request

import auditstream.flask as flask_module
from auditstream import audit
from auditstream.flask import Auditstream

ACTOR = "X-Test-Actor"
DOCS = pathlib.Path(__file__).resolve().parents[2] / "docs" / "flask.md"


def header_actor(req: Request) -> dict[str, str] | None:
    actor = req.headers.get(ACTOR)
    return None if actor is None else {"type": "user", "id": actor}


def current_id() -> str | None:
    scope = audit.current()
    return None if scope is None else scope.actor.id


def make_app(start: Any) -> tuple[Flask, dict[str, Any]]:
    """`start(fn)` runs `fn` elsewhere and waits for it."""
    seen: dict[str, Any] = {}
    app = Flask(__name__)
    app.testing = True
    Auditstream(app, actor=header_actor)

    @app.get("/handoff")
    def handoff() -> dict[str, Any]:
        def work() -> None:
            seen["request_header"] = request.headers.get(ACTOR)
            seen["actor"] = current_id()

        def bound_work() -> None:
            seen["bound"] = current_id()

        seen["view"] = current_id()
        start(copy_current_request_context(work))
        start(copy_current_request_context(audit.bind(bound_work)))
        return {}

    return app, seen


def in_thread(fn: Any) -> None:
    thread = threading.Thread(target=fn)
    thread.start()
    thread.join()


def in_greenlet(fn: Any) -> None:
    # Imported here: gevent has no wheel for Python 3.15 yet (pyproject.toml), where only this
    # test fails, as the gunicorn gevent test does.
    import gevent  # noqa: PLC0415

    gevent.spawn(fn).get()


def test_copy_current_request_context_in_a_thread_has_the_request_but_no_actor() -> None:
    app, seen = make_app(in_thread)
    assert app.test_client().get("/handoff", headers={ACTOR: "alice"}).status_code == 200
    assert seen == {"view": "alice", "request_header": "alice", "actor": None, "bound": "alice"}


def test_copy_current_request_context_in_gevent_spawn_has_the_request_but_no_actor() -> None:
    app, seen = make_app(in_greenlet)
    assert app.test_client().get("/handoff", headers={ACTOR: "alice"}).status_code == 200
    assert seen == {"view": "alice", "request_header": "alice", "actor": None, "bound": "alice"}


def test_docs_say_copy_current_request_context_does_not_carry_the_actor() -> None:
    text = DOCS.read_text(encoding="utf-8")
    assert "copy_current_request_context" in text, (
        "docs/flask.md does not say that work run through Flask's copy_current_request_context "
        "(threads, gevent.spawn) writes without the request's actor unless wrapped in audit.bind"
    )
    assert "gevent.spawn" in text or "greenlet" in text.split("## Workers")[0], (
        "docs/flask.md gives hand-off advice for threads only, not for greenlets"
    )


def test_docs_show_copy_current_request_context_with_audit_bind() -> None:
    text = " ".join(DOCS.read_text(encoding="utf-8").split())
    assert "copy_current_request_context(audit.bind(" in text
    assert "gevent.spawn(copy_current_request_context(audit.bind(" in text


def test_module_docstring_says_copy_current_request_context_needs_audit_bind() -> None:
    doc = " ".join((flask_module.__doc__ or "").split())
    assert "copy_current_request_context(audit.bind(" in doc
    assert "gevent.spawn" in doc
