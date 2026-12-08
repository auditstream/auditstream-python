"""The Flask extension with Flask's test client, without a database (DESIGN 6 and 7): one scope
per request and none leaking out, the resolvers, `required` and `exempt`, errors, streamed
responses and the paths around the middleware."""

from __future__ import annotations

import asyncio
import functools
import io
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from flask import (
    Blueprint,
    Flask,
    Request,
    copy_current_request_context,
    current_app,
    g,
    request,
    send_file,
    stream_with_context,
)
from flask_sqlalchemy import SQLAlchemy
from werkzeug.exceptions import Unauthorized
from werkzeug.test import EnvironBuilder
from werkzeug.wsgi import FileWrapper

from auditstream import Context, InvalidActorError, Scope, UnsupportedDriverError, audit
from auditstream._scope import _current
from auditstream.flask import ActorRequiredError, Auditstream

ACTOR = "X-Test-Actor"


def header_actor(req: Request) -> dict[str, str] | None:
    actor = req.headers.get(ACTOR)
    return None if actor is None else {"type": "user", "id": actor}


def current_id() -> str | None:
    scope = audit.current()
    return None if scope is None else scope.actor.id


def make_app(**options: Any) -> tuple[Flask, Auditstream]:
    app = Flask(__name__)
    app.testing = True

    @app.get("/me")
    def me() -> dict[str, Any]:
        return {"id": current_id()}

    options.setdefault("actor", header_actor)
    return app, Auditstream(app, **options)


def as_(actor: str) -> dict[str, str]:
    return {ACTOR: actor}


def test_each_request_has_its_own_scope_and_none_leaks() -> None:
    app, _ = make_app()
    client = app.test_client()
    # A scope left in the worker's context reaches no request, and no request changes it.
    with audit.scope({"type": "service", "id": "worker"}) as outer:
        assert client.get("/me", headers=as_("alice")).json == {"id": "alice"}
        assert client.get("/me").json == {"id": None}
        assert client.get("/me", headers=as_("bob")).json == {"id": "bob"}
        assert audit.current() is outer
    assert audit.current() is None


def test_the_resolvers_receive_the_request_and_context_needs_an_actor() -> None:
    seen: list[tuple[str, str]] = []

    def actor(req: Request) -> dict[str, str] | None:
        assert isinstance(req, Request)
        seen.append(("actor", req.path))
        return header_actor(req)

    def context(req: Request) -> Context:
        seen.append(("context", req.path))
        return Context(request_id=req.headers["X-Request-Id"])

    app, _ = make_app(actor=actor, context=context)

    @app.get("/context")
    def context_view() -> dict[str, Any]:
        scope = audit.current()
        assert scope is not None
        assert scope.context is not None
        return {"request_id": scope.context.request_id}

    client = app.test_client()
    got = client.get("/context", headers={**as_("alice"), "X-Request-Id": "req-1"})
    assert got.json == {"request_id": "req-1"}
    assert client.get("/me").json == {"id": None}
    # Without an actor, the resolver is called again just before the view (blueprint hooks).
    assert seen == [
        ("actor", "/context"),
        ("context", "/context"),
        ("actor", "/me"),
        ("actor", "/me"),
    ]


def test_an_actor_object_and_its_mapping_build_the_same_scope() -> None:
    scopes: list[Scope | None] = []
    app, _ = make_app(actor=lambda req: Scope.build({"type": "user", "id": "alice"}).actor)

    @app.get("/scope")
    def scope_view() -> str:
        scopes.append(audit.current())
        return ""

    app.test_client().get("/scope")
    assert scopes[0] is not None
    assert scopes[0].comment == Scope.build({"type": "user", "id": "alice"}).comment


def test_required_denies_a_request_without_an_actor_before_the_view() -> None:
    app, ext = make_app(required=True)
    ran: list[str] = []

    @app.get("/write")
    def write() -> str:
        ran.append("write")
        return "written"

    @app.get("/health")
    @ext.exempt
    def health() -> dict[str, Any]:
        return {"id": current_id()}

    client = app.test_client()
    denied = client.get("/write")
    assert denied.status_code == 401
    assert b"an actor is required" in denied.data
    assert ran == []
    assert client.get("/write", headers=as_("alice")).data == b"written"
    assert client.get("/health").json == {"id": None}
    assert client.get("/health", headers=as_("bob")).json == {"id": "bob"}
    # Routing errors run no view: they are answered as they are.
    assert client.get("/nowhere").status_code == 404
    assert client.delete("/write").status_code == 405


def test_static_files_are_exempt(tmp_path: Any) -> None:
    (tmp_path / "app.css").write_text("body {}")
    app = Flask(__name__, static_folder=str(tmp_path), static_url_path="/static")
    blueprint = Blueprint(
        "pages",
        __name__,
        static_folder=str(tmp_path),
        static_url_path="/static",
        url_prefix="/pages",
    )
    app.register_blueprint(blueprint)
    Auditstream(app, actor=header_actor, required=True)
    client = app.test_client()
    for path in ("/static/app.css", "/pages/static/app.css"):
        with client.get(path) as response:
            assert response.status_code == 200, path


# A handler of a base class (InvalidActorError) is not reached: the extension's own handler of
# ActorRequiredError is the closer match.
@pytest.mark.parametrize("handled", [ActorRequiredError, 401])
def test_the_401_can_be_rendered_by_the_application(handled: Any) -> None:
    app, _ = make_app(required=True)

    @app.errorhandler(handled)
    def render(error: Exception) -> tuple[dict[str, str], int]:
        code = getattr(error, "code", None)
        return {"error": str(code), "type": type(error).__name__}, 401

    denied = app.test_client().get("/me")
    assert denied.status_code == 401
    if handled == 401:
        assert denied.json == {"error": "401", "type": "Unauthorized"}
    else:
        assert denied.json == {"error": "INVALID_ACTOR", "type": "ActorRequiredError"}


def test_a_handler_registered_before_init_app_is_kept() -> None:
    app = Flask(__name__)
    app.add_url_rule("/", "home", lambda: "home")
    app.register_error_handler(ActorRequiredError, lambda error: ("mine", 403))
    Auditstream(app, actor=header_actor, required=True)
    assert app.test_client().get("/").data == b"mine"


def test_actor_required_error() -> None:
    error = ActorRequiredError()
    assert isinstance(error, InvalidActorError)
    assert error.code == "INVALID_ACTOR"
    assert error.status_code == 401


def test_resolver_exceptions_propagate_unchanged() -> None:
    class Broken(Exception):
        pass

    def actor(req: Request) -> None:
        raise Broken

    app, _ = make_app(actor=actor)
    with pytest.raises(Broken):
        app.test_client().get("/me")
    app.testing = False
    assert app.test_client().get("/me").status_code == 500


def test_an_invalid_actor_is_a_server_error() -> None:
    app, _ = make_app(actor=lambda req: {"type": "robot", "id": "r2"})
    with pytest.raises(InvalidActorError):
        app.test_client().get("/me")
    app.testing = False
    assert app.test_client().get("/me").status_code == 500


def test_error_handlers_run_under_the_scope_of_the_request() -> None:
    app, _ = make_app()
    app.testing = False

    @app.get("/fail")
    def fail() -> str:
        raise LookupError

    @app.errorhandler(LookupError)
    def handle(error: LookupError) -> tuple[dict[str, Any], int]:
        return {"id": current_id()}, 409

    failed = app.test_client().get("/fail", headers=as_("alice"))
    assert (failed.status_code, failed.json) == (409, {"id": "alice"})


@pytest.mark.parametrize("with_context", [False, True])
def test_streamed_responses_keep_the_scope_until_closed(with_context: bool) -> None:
    app, _ = make_app()
    closed: list[str | None] = []

    @app.get("/stream")
    def stream() -> Any:
        def chunks() -> Iterator[str]:
            try:
                for _ in range(3):
                    yield f"{current_id()},"
            finally:
                closed.append(current_id())

        return stream_with_context(chunks()) if with_context else chunks()

    client = app.test_client()
    with client.get("/stream", headers=as_("alice"), buffered=False) as response:
        assert audit.current() is None
        assert b"".join(response.response) == b"alice,alice,alice,"
    with client.get("/stream", headers=as_("bob"), buffered=False) as response:
        assert next(iter(response.response)) == b"bob,"
    # Closed early: the generator's `finally` runs at close(), still in its request's scope.
    assert closed == ["alice", "bob"]
    assert audit.current() is None


def test_file_wrapper_responses_pass_through() -> None:
    app, _ = make_app()

    @app.get("/file")
    def file() -> Any:
        return send_file(io.BytesIO(b"data"), mimetype="text/plain")

    environ = EnvironBuilder(path="/file").get_environ()
    environ["wsgi.file_wrapper"] = FileWrapper
    result = app.wsgi_app(environ, lambda status, headers, exc_info=None: lambda data: None)
    assert isinstance(result, FileWrapper)
    assert b"".join(result) == b"data"
    result.close()


def test_a_request_context_pushed_by_hand_resets_its_scope_on_teardown() -> None:
    app, _ = make_app()
    with app.test_request_context("/me", headers=as_("alice")):
        app.preprocess_request()
        assert current_id() == "alice"
    assert audit.current() is None


def test_one_extension_on_two_apps_with_their_own_settings() -> None:
    ext = Auditstream(actor=header_actor)
    first, second = Flask("first"), Flask("second")
    for app in (first, second):
        app.add_url_rule("/me", "me", lambda: {"id": current_id()})
    ext.init_app(first)
    ext.init_app(second, actor=lambda req: {"type": "service", "id": "job"}, required=True)
    assert first.test_client().get("/me").json == {"id": None}
    assert second.test_client().get("/me").json == {"id": "job"}
    with pytest.raises(RuntimeError, match="already initialized"):
        ext.init_app(first)
    with pytest.raises(TypeError, match="actor"):
        Auditstream(Flask("third"))


def test_the_hook_runs_after_those_registered_before_it() -> None:
    app = Flask(__name__)

    @app.before_request
    def authenticate() -> None:
        request.environ["user"] = "carol"

    Auditstream(app, actor=lambda req: {"type": "user", "id": req.environ["user"]})
    app.add_url_rule("/me", "me", lambda: {"id": current_id()})
    assert app.test_client().get("/me").json == {"id": "carol"}


def test_a_request_context_pushed_inside_a_view_keeps_the_actor_of_the_request() -> None:
    """A context pushed by hand inside a request (to build a URL or render a mail, say) runs
    the hooks for its own actor; once it is popped, the request writes as its own actor again."""
    app, _ = make_app()

    @app.get("/nested")
    def nested() -> dict[str, Any]:
        before = current_id()
        with app.test_request_context("/me", headers=as_("mallory")):
            app.preprocess_request()
            inside = current_id()
        return {"ids": [before, inside, current_id()]}

    got = app.test_client().get("/nested", headers=as_("alice"))
    assert got.json == {"ids": ["alice", "mallory", "alice"]}


def test_teardown_functions_run_under_the_scope_on_both_paths() -> None:
    seen: list[str | None] = []
    app = Flask(__name__)
    app.add_url_rule("/me", "me", lambda: {"id": current_id()})

    # Registered before the extension's: teardown functions run in reverse order.
    @app.teardown_request
    def record(_error: BaseException | None) -> None:
        seen.append(current_id())

    Auditstream(app, actor=header_actor)
    with app.test_request_context("/me", headers=as_("alice")):
        app.preprocess_request()
    app.test_client().get("/me", headers=as_("bob"))
    assert seen == ["alice", "bob"]
    assert audit.current() is None


def test_automatic_options_answers_need_no_actor() -> None:
    """CORS preflights carry no credentials; Flask answers OPTIONS without running the view."""
    app, _ = make_app(required=True)

    @app.post("/write")
    def write() -> str:
        return "written"

    @app.route("/own-options", methods=["OPTIONS"])
    def own_options() -> str:
        return "view"

    client = app.test_client()
    assert client.options("/write").status_code == 200
    assert client.post("/write").status_code == 401
    # A view that answers OPTIONS itself is not exempt.
    assert client.options("/own-options").status_code == 401


def test_unauthorized_as_a_base_breaks_the_401() -> None:
    """Why ActorRequiredError does not derive from werkzeug's Unauthorized, as DESIGN 1.7
    writes: `code` would be "INVALID_ACTOR", which Flask uses as the HTTP status."""

    class Both(InvalidActorError, Unauthorized):
        def __init__(self, message: str) -> None:
            Unauthorized.__init__(self, description=message)  # werkzeug's attributes

    app = Flask(__name__)
    handled: list[Exception] = []

    @app.errorhandler(401)
    def render(error: Exception) -> tuple[str, int]:
        handled.append(error)
        return "", 401

    @app.get("/")
    def view() -> str:
        raise Both("no actor")

    assert Both.code == "INVALID_ACTOR"
    assert app.test_client().get("/").status == "0 INVALID_ACTOR"
    assert handled == []


def test_only_flask_static_views_are_exempt() -> None:
    """An ordinary view named `static` is not a static file view: `required` applies to it."""
    no_static = Flask(__name__, static_folder=None)
    admin = Blueprint("admin", __name__, url_prefix="/admin")  # no static folder

    @no_static.post("/static", endpoint="static")
    def static() -> str:
        return "ran"

    @admin.post("/static-pages", endpoint="static")
    def admin_static() -> str:
        return "ran"

    no_static.register_blueprint(admin)
    Auditstream(no_static, actor=header_actor, required=True)
    client = no_static.test_client()
    assert client.post("/static").status_code == 401
    assert client.post("/admin/static-pages").status_code == 401


def test_a_context_pushed_after_an_earlier_hook_stopped_the_request_is_reset() -> None:
    """An earlier before_request function stops the request before the extension's hook; a
    context pushed by hand in the error handler must not leave its actor to the request."""
    app = Flask(__name__)
    app.add_url_rule("/me", "me", lambda: {"id": current_id()})

    @app.before_request
    def authenticate() -> None:
        if ACTOR not in request.headers:
            raise LookupError

    Auditstream(app, actor=header_actor)

    @app.errorhandler(LookupError)
    def handle(error: LookupError) -> tuple[dict[str, Any], int]:
        with app.test_request_context("/me", headers=as_("mallory")):
            app.preprocess_request()
            inside = current_id()
        return {"inside": inside, "after": current_id()}, 403

    assert app.test_client().get("/me").json == {"inside": "mallory", "after": None}


def test_a_context_pushed_inside_a_request_without_an_actor_has_none() -> None:
    """A context pushed by hand is a request of its own: no actor means no scope inside it."""
    app, _ = make_app()

    @app.get("/nested")
    def nested() -> dict[str, Any]:
        with app.test_request_context("/me"):
            app.preprocess_request()
            inside = current_id()
        return {"inside": inside, "after": current_id()}

    got = app.test_client().get("/nested", headers=as_("alice"))
    assert got.json == {"inside": None, "after": "alice"}


def wrapping(view: Any) -> Any:
    @functools.wraps(view)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return view(*args, **kwargs)

    return wrapper


def test_exempt_goes_under_the_route_decorator_and_redirects_need_no_actor() -> None:
    app, ext = make_app(required=True)

    @app.get("/health/")
    @ext.exempt
    @wrapping
    def health() -> str:
        return "ok"

    # A decorator above `ext.exempt` makes another function: that endpoint is not exempt.
    @app.get("/status")
    @wrapping
    @ext.exempt
    def status() -> str:
        return "ok"

    client = app.test_client()
    assert client.get("/health/").data == b"ok"
    assert client.get("/status").status_code == 401
    assert client.get("/status", headers=as_("alice")).data == b"ok"
    # The trailing-slash redirect runs no view.
    assert client.get("/health").status_code == 308


def test_an_endpoint_built_from_an_exempt_view_is_not_exempt() -> None:
    # S-090: an exemption covers only the function `ext.exempt` returned. An endpoint made from
    # it by a decorator that copies its attributes must not be exempt too (it failed open).
    app, ext = make_app(required=True)

    @app.get("/health")
    @ext.exempt
    def health() -> dict[str, Any]:
        return {"id": current_id()}

    def admin_only(view: Any) -> Any:
        @functools.wraps(view)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            return view(*args, **kwargs)

        return wrapper

    app.add_url_rule("/admin/purge", "purge", admin_only(health))
    client = app.test_client()
    assert client.get("/health").json == {"id": None}
    assert client.get("/admin/purge").status_code == 401
    assert client.get("/admin/purge", headers=as_("root")).json == {"id": "root"}


def test_an_exemption_belongs_to_the_extension_that_made_it() -> None:
    """A view exempted by one extension is not exempt on another extension's app."""
    lenient = Auditstream(actor=header_actor)
    strict = Auditstream(actor=header_actor, required=True)

    @lenient.exempt
    def view() -> str:
        return "ran"

    first, second = Flask("first"), Flask("second")
    for app in (first, second):
        app.add_url_rule("/", "view", view)
    lenient.init_app(first, required=True)
    strict.init_app(second)
    assert first.test_client().get("/").status_code == 200
    assert second.test_client().get("/").status_code == 401


def test_the_hook_run_twice_by_hand_still_resets_on_teardown() -> None:
    app, _ = make_app()
    with app.test_request_context("/me", headers=as_("mallory")):
        app.preprocess_request()
        app.preprocess_request()
        assert current_id() == "mallory"
    assert audit.current() is None


def test_a_second_hook_without_an_actor_clears_the_middleware_scope() -> None:
    # S-092: on the middleware path, as by hand, a hook run again whose resolver now finds no
    # actor leaves no scope; the earlier actor must not stay.
    gone = False

    def actor(req: Request) -> dict[str, str] | None:
        return None if gone else header_actor(req)

    app, _ = make_app(actor=actor)

    @app.get("/logout")
    def logout() -> dict[str, Any]:
        nonlocal gone
        before = current_id()
        gone = True
        current_app.preprocess_request()
        return {"ids": [before, current_id()]}

    client = app.test_client()
    assert client.get("/logout", headers=as_("alice")).json == {"ids": ["alice", None]}
    assert audit.current() is None


def test_async_views_see_the_scope_of_their_request() -> None:
    app, _ = make_app()

    @app.get("/async")
    async def async_view() -> dict[str, Any]:
        before = current_id()
        # Tasks copy the coroutine's context, which asgiref copied from the request's.
        tasks = [asyncio.create_task(asyncio.to_thread(current_id)) for _ in range(2)]
        await asyncio.sleep(0)
        return {"ids": [before, *await asyncio.gather(*tasks), current_id()]}

    client = app.test_client()
    assert client.get("/async", headers=as_("alice")).json == {"ids": ["alice"] * 4}
    assert client.get("/async").json == {"ids": [None] * 4}
    assert audit.current() is None


def sqlalchemy_app(uri: str = "postgresql+psycopg://") -> tuple[Flask, SQLAlchemy]:
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = uri
    return app, SQLAlchemy()


def test_sqlalchemy_needs_db_initialized_on_the_app_first() -> None:
    app, db = sqlalchemy_app()
    with pytest.raises(RuntimeError, match=r"db\.init_app\(app\) first"):
        Auditstream(app, actor=header_actor, sqlalchemy=db)
    assert "auditstream" not in app.extensions
    # Another SQLAlchemy instance than the one initialized on the app.
    db.init_app(app)
    with pytest.raises(RuntimeError, match=r"db\.init_app\(app\) first"):
        Auditstream().init_app(app, actor=header_actor, sqlalchemy=SQLAlchemy())
    Auditstream(app, actor=header_actor, sqlalchemy=db)
    assert "auditstream" in app.extensions


def test_sqlalchemy_engines_on_another_driver_are_refused() -> None:
    app, db = sqlalchemy_app("sqlite://")
    db.init_app(app)
    with pytest.raises(UnsupportedDriverError, match="sqlite"):
        Auditstream(app, actor=header_actor, sqlalchemy=db)
    assert "auditstream" not in app.extensions


# S-094: every engine is checked before any is instrumented, so a refused app keeps none.


def test_a_bind_on_another_dialect_instruments_no_engine() -> None:
    from sqlalchemy import event  # noqa: PLC0415

    from auditstream.sqlalchemy import _listener  # noqa: PLC0415

    app, db = sqlalchemy_app()
    app.config["SQLALCHEMY_BINDS"] = {"reports": "postgresql+psycopg://", "cache": "sqlite://"}
    db.init_app(app)
    with pytest.raises(UnsupportedDriverError, match="sqlite"):
        Auditstream(app, actor=header_actor, sqlalchemy=db)
    assert "auditstream" not in app.extensions
    listener = _listener("psycopg")
    with app.app_context():
        engines = db.engines
        assert set(engines) == {None, "reports", "cache"}
        for engine in engines.values():
            assert not event.contains(engine, "connect", listener)
            assert not event.contains(engine, "checkout", listener)


# F-036 (audit proof): a copy of a hand-pushed request context, made with Flask's public
# `copy_current_request_context`, shares the request object with the context it copies.


def test_f036_a_copied_nested_context_run_in_a_thread_keeps_the_request_actor() -> None:

    app, _ = make_app()
    errors: list[str] = []
    in_thread: list[str | None] = []

    @app.get("/nested-thread")
    def nested() -> dict[str, Any]:
        before = current_id()
        with app.test_request_context("/me", headers=as_("mallory")):
            app.preprocess_request()
            inside = current_id()

            def work() -> None:
                in_thread.append(current_id())

            task = copy_current_request_context(audit.bind(work))

            def run() -> None:
                try:
                    task()
                except Exception as error:  # recorded for the assertion
                    errors.append(type(error).__name__)

            thread = threading.Thread(target=run)
            thread.start()
            thread.join()
        return {"ids": [before, inside, current_id()]}

    got = app.test_client().get("/nested-thread", headers=as_("alice"))
    assert (got.json, in_thread, errors) == (
        {"ids": ["alice", "mallory", "alice"]},
        ["mallory"],
        [],
    )


def test_f036_a_copied_top_level_context_run_in_a_thread_leaks_no_scope() -> None:

    app, _ = make_app()
    errors: list[str] = []
    with app.test_request_context("/me", headers=as_("alice")):
        app.preprocess_request()
        task = copy_current_request_context(audit.bind(lambda: None))

        def run() -> None:
            try:
                task()
            except Exception as error:  # recorded for the assertion
                errors.append(type(error).__name__)

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
    leaked = current_id()
    if audit.current() is not None:  # do not leak into the next tests of this process
        _current.set(None)
    assert (leaked, errors) == (None, [])


def test_f036_a_copied_nested_context_called_in_the_same_thread_keeps_the_nested_actor() -> None:

    app, _ = make_app()

    @app.get("/nested-sync")
    def nested() -> dict[str, Any]:
        with app.test_request_context("/me", headers=as_("mallory")):
            app.preprocess_request()
            copy_current_request_context(lambda: None)()
            inside = current_id()
        return {"inside_nested": inside, "after": current_id()}

    got = app.test_client().get("/nested-sync", headers=as_("alice"))
    assert got.json == {"inside_nested": "mallory", "after": "alice"}


def test_teardown_appcontext_runs_under_the_scope_on_both_paths() -> None:
    """F-040: on the middleware path, `teardown_appcontext` functions see the request's actor;
    on a request context pushed by hand, the extension resets the scope in `teardown_request`,
    before Flask pops the app context, so a `teardown_appcontext` function that writes (commits
    a session, say) writes without an actor. Fails on the base for the hand-pushed path."""
    seen: list[tuple[str, str | None]] = []
    app = Flask(__name__)
    app.add_url_rule("/me", "me", lambda: {"id": current_id()})

    @app.teardown_appcontext
    def record(_error: BaseException | None) -> None:
        seen.append(("teardown_appcontext", current_id()))

    Auditstream(app, actor=header_actor)
    app.test_client().get("/me", headers=as_("bob"))
    with app.test_request_context("/me", headers=as_("alice")):
        app.preprocess_request()
        assert current_id() == "alice"
    assert seen == [("teardown_appcontext", "bob"), ("teardown_appcontext", "alice")]
    assert audit.current() is None


def test_a_context_of_another_app_pushed_inside_a_request_resets_after_its_app_teardown() -> None:
    """F-040, the nested variant: a context of another app pushes its own app context, whose
    `teardown_appcontext` functions run under its scope; the request then keeps its actor."""
    outer, _ = make_app()
    inner, _ = make_app()
    seen: list[str | None] = []
    inner.teardown_appcontext(lambda _error: seen.append(current_id()))

    @outer.get("/nested-app")
    def nested() -> dict[str, Any]:
        with inner.test_request_context("/me", headers=as_("mallory")):
            inner.preprocess_request()
        return {"after": current_id()}

    got = outer.test_client().get("/nested-app", headers=as_("alice"))
    assert (got.json, seen) == ({"after": "alice"}, ["mallory"])


def blueprint_auth_app(**options: Any) -> tuple[Flask, list[str | None]]:
    """F-062: authentication in a blueprint `before_request` hook, which Flask runs after every
    app-level one, the extension's included; the resolver reads what the hook loaded."""
    app = Flask(__name__)
    api = Blueprint("api", __name__, url_prefix="/api")
    ran: list[str | None] = []

    @api.before_request
    def load_user() -> None:
        g.user = request.headers.get(ACTOR)

    @api.get("/me")
    def me() -> dict[str, Any]:
        ran.append(current_id())
        return {"id": current_id()}

    app.register_blueprint(api)

    def g_user(_req: Request) -> dict[str, str] | None:
        writer = g.get("user")
        return None if writer is None else {"type": "user", "id": writer}

    Auditstream(app, actor=g_user, **options)
    return app, ran


@pytest.mark.parametrize("required", [False, True])
def test_f062_a_blueprint_authentication_hook_gives_the_actor(required: bool) -> None:
    app, ran = blueprint_auth_app(required=required)
    client = app.test_client()
    with audit.scope({"type": "service", "id": "worker"}) as outer:
        for writer in ("alice", "bob"):
            assert client.get("/api/me", headers=as_(writer)).json == {"id": writer}
        assert audit.current() is outer
    # Without an actor once the blueprint hooks ran: denied before the view, or no scope.
    assert client.get("/api/me").status_code == (401 if required else 200)
    assert ran == (["alice", "bob"] if required else ["alice", "bob", None])


def test_a_scope_opened_before_the_view_of_a_hand_pushed_context_is_reset() -> None:
    app, ran = blueprint_auth_app()
    with app.test_request_context("/api/me", headers=as_("alice")):
        assert app.preprocess_request() is None
        assert current_id() is None  # the blueprint hook loaded the user, after the resolver
        assert app.dispatch_request() == {"id": "alice"}
        assert current_id() == "alice"
    assert audit.current() is None
    assert ran == ["alice"]
