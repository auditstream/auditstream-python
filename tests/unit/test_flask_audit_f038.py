"""Audit proof F-038: code that runs in a request before the extension's `before_request` hook
(app-level `before_request` functions registered before `Auditstream`, `request_started`
receivers, URL value preprocessors) runs without the request's actor, and docs/flask.md, which
asks to initialize Auditstream after the authentication extensions, does not say so.

When the actor comes from a blueprint `before_request` function, the scope opens just before the
view (item 308-11), so blueprint `before_request` functions run without it too.

The behavior tests pin what the SDK does: no actor, fail closed. The docs tests failed on the
base (item 308-24): the "Set up" bullet about the hook order said nothing about those hooks
writing without an actor."""

from __future__ import annotations

import pathlib
import re
from typing import Any

from flask import Blueprint, Flask, Request, g, request, request_started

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


def test_hooks_that_run_before_the_extension_have_no_actor() -> None:
    seen: dict[str, Any] = {}
    app = Flask(__name__)
    app.testing = True

    @app.url_value_preprocessor
    def preprocess(_endpoint: str | None, _values: dict[str, Any] | None) -> None:
        seen["url_value_preprocessor"] = current_id()

    # The usual authentication hook, which also updates `user.last_seen` and commits.
    @app.before_request
    def authenticate() -> None:
        seen["earlier_before_request"] = current_id()

    def started(_sender: Flask, **_extra: object) -> None:
        seen["request_started"] = current_id()

    request_started.connect(started, app)
    Auditstream(app, actor=header_actor)  # last, as docs/flask.md asks

    @app.get("/me")
    def me() -> dict[str, Any]:
        seen["view"] = current_id()
        return {}

    try:
        assert app.test_client().get("/me", headers={ACTOR: "alice"}).status_code == 200
    finally:
        request_started.disconnect(started, app)
    assert seen == {
        "request_started": None,
        "url_value_preprocessor": None,
        "earlier_before_request": None,
        "view": "alice",
    }


def test_docs_say_hooks_before_the_extension_write_without_an_actor() -> None:
    text = DOCS.read_text(encoding="utf-8")
    setup = text.split("## Set up", 1)[1].split("\n## ", 1)[0]
    bullet = " ".join(next(p for p in setup.split("\n- ") if "before_request" in p).split())
    # A sentence that names the earlier hooks and says they have no actor; "a request without
    # an actor" (the resolver's `None`) does not count.
    sentences = re.split(r"(?<=[.:;])\s", bullet)
    assert any(
        re.search(r"registered before|earlier|request_started", s)
        and re.search(r"\b(no actor|without (an |the )?actor)\b", s)
        for s in sentences
    ), (
        "docs/flask.md 'Set up' says the hook runs after the before_request functions already "
        "registered, but not that those functions (and request_started receivers) write "
        f"without an actor:\n{bullet}"
    )


def test_blueprint_hooks_run_before_a_scope_their_actor_opens() -> None:
    seen: dict[str, Any] = {}
    app = Flask(__name__)
    app.testing = True
    Auditstream(app, actor=lambda _req: g.get("actor"))
    bp = Blueprint("api", __name__)

    @bp.before_request
    def authenticate() -> None:
        actor = request.headers.get(ACTOR)
        g.actor = None if actor is None else {"type": "user", "id": actor}
        seen["authenticating_hook"] = current_id()

    @bp.before_request
    def touch_last_seen() -> None:
        seen["later_blueprint_hook"] = current_id()

    @bp.get("/me")
    def me() -> dict[str, Any]:
        seen["view"] = current_id()
        return {}

    app.register_blueprint(bp)
    assert app.test_client().get("/me", headers={ACTOR: "alice"}).status_code == 200
    assert seen == {"authenticating_hook": None, "later_blueprint_hook": None, "view": "alice"}


def set_up_bullet() -> str:
    text = DOCS.read_text(encoding="utf-8")
    setup = text.split("## Set up", 1)[1].split("\n## ", 1)[0]
    return " ".join(next(p for p in setup.split("\n- ") if "before_request" in p).split())


def test_docs_say_blueprint_before_request_functions_write_without_an_actor() -> None:
    sentences = re.split(r"(?<=[.:;])\s", set_up_bullet())
    assert any(
        "blueprint" in s and re.search(r"\b(no actor|without (an |the )?actor)\b", s)
        for s in sentences
    ), set_up_bullet()


def test_module_docstring_says_earlier_hooks_have_no_actor() -> None:
    doc = " ".join((flask_module.__doc__ or "").split())
    assert "request_started" in doc
    assert re.search(r"\b(no actor|without (an |the )?actor)\b", doc), doc
