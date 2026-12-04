"""Audit proof F-039: CLI commands, `app.app_context()` and `app.test_request_context()` outside
a request run without an actor, and docs/flask.md only says so for `flask db upgrade`.

The behavior tests pin what the SDK does: no actor, fail closed, and `audit.scope` gives one. The
docs tests failed on the base (item 308-24): docs/flask.md had no advice for work outside
requests (CLI commands, scripts, background jobs) to open `audit.scope(...)`."""

from __future__ import annotations

import pathlib
from typing import Any

import pytest
from flask import Flask, Request

from auditstream import Actor, audit
from auditstream.flask import Auditstream

ACTOR = "X-Test-Actor"
DOCS = pathlib.Path(__file__).resolve().parents[2] / "docs" / "flask.md"


def header_actor(req: Request) -> dict[str, str] | None:
    actor = req.headers.get(ACTOR)
    return None if actor is None else {"type": "user", "id": actor}


def current_id() -> str | None:
    scope = audit.current()
    return None if scope is None else scope.actor.id


def test_cli_commands_and_contexts_outside_requests_have_no_actor() -> None:
    seen: dict[str, Any] = {}
    app = Flask(__name__)
    app.testing = True
    Auditstream(app, actor=header_actor)

    @app.cli.command("nightly")
    def nightly() -> None:
        seen["cli_command"] = current_id()
        with app.app_context():
            seen["app_context"] = current_id()
        # A request context pushed by hand without preprocess_request() runs no before_request.
        with app.test_request_context("/", headers={ACTOR: "alice"}):
            seen["test_request_context"] = current_id()

    result = app.test_cli_runner().invoke(args=["nightly"])
    assert result.exit_code == 0, result.output
    assert seen == {"cli_command": None, "app_context": None, "test_request_context": None}


def test_docs_say_how_to_attribute_work_outside_requests() -> None:
    text = DOCS.read_text(encoding="utf-8")
    message = (
        "docs/flask.md does not tell users that CLI commands, app_context() scripts and "
        "background jobs write without an actor unless they open audit.scope(...); the only "
        "mention is `flask db upgrade`"
    )
    assert "audit.scope" in text, message
    assert "cli" in text.lower() or "app_context" in text, message


def test_audit_scope_gives_cli_work_its_actor() -> None:
    seen: dict[str, Any] = {}
    app = Flask(__name__)
    app.testing = True
    Auditstream(app, actor=header_actor)

    @app.cli.command("nightly")
    def nightly() -> None:
        with audit.scope(Actor.system("nightly")), app.app_context():
            seen["cli_command"] = current_id()

    result = app.test_cli_runner().invoke(args=["nightly"])
    assert result.exit_code == 0, result.output
    assert seen == {"cli_command": "nightly"}


def outside_requests() -> str:
    parts = DOCS.read_text(encoding="utf-8").split("\n## Outside requests\n", 1)
    assert len(parts) == 2, "docs/flask.md has no 'Outside requests' section"
    return " ".join(parts[1].split("\n## ", 1)[0].split())


@pytest.mark.parametrize(
    "needle", ["CLI", "app_context()", "test_request_context()", "with audit.scope(Actor.system("]
)
def test_outside_requests_section_covers(needle: str) -> None:
    assert needle in outside_requests()
