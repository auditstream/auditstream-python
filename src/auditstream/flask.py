"""Flask extension (DESIGN 6): one scope per request, for the actor the application resolves.

```python
from auditstream.flask import Auditstream

ext = Auditstream(app, actor=lambda request: ..., required=True)

@app.get("/health")
@ext.exempt
def health(): ...
```

`init_app` wraps `app.wsgi_app`: each request runs in a fresh copy of the worker's
`contextvars.Context`, where no scope is active, and so does each step of its response iterable,
up to `close()`. A `before_request` function, appended after those already registered at app
level, resolves the actor and opens the scope there, so the scope lasts until the server closes
the response, for streamed responses too, and never reaches another request. Flask runs
blueprint `before_request` functions after every app-level one: when the first call found no
actor, the resolver is called again just before the view (the extension wraps
`app.dispatch_request`), so authentication in a blueprint hook gives the actor, and the
`required` check is made there. Initialize the extension after the authentication extensions
whose user the resolver reads.

What runs before the scope opens writes with no actor: `request_started` receivers, URL value
preprocessors and `before_request` functions registered before the extension, and, when the
actor comes from a blueprint hook, every blueprint `before_request` function. Outside a
dispatched request (CLI commands, `app.app_context()`, a `test_request_context()` pushed by
hand) no scope opens: wrap such work in `audit.scope(Actor.system(...))`.

`copy_current_request_context` does not carry the scope: a copied function sees the request but
runs under the scope current where it is called, none in a new thread or greenlet. Bind it first:
`Thread(target=copy_current_request_context(audit.bind(fn)))`,
`gevent.spawn(copy_current_request_context(audit.bind(fn)))`.

With Flask-SQLAlchemy, `Auditstream(app, actor=..., sqlalchemy=db)` after `db.init_app(app)`
instruments every engine of `db` for the app (`auditstream.sqlalchemy.instrument_engine`). Async
views run through asgiref, which copies the request's context, so they see its scope; they are
not supported under gunicorn's gevent worker, where asgiref hangs or fails.
"""

from __future__ import annotations

import contextvars
import functools
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, TypeVar, cast, final

from flask import Blueprint, Flask, Request, current_app, request, request_started
from flask.ctx import AppContext, RequestContext
from flask.globals import app_ctx, request_ctx
from werkzeug.exceptions import Unauthorized

from auditstream._model import Actor, Context, Scope
from auditstream._scope import _current
from auditstream.errors import InvalidActorError

if TYPE_CHECKING:
    from _typeshed.wsgi import StartResponse, WSGIApplication, WSGIEnvironment
    from flask_sqlalchemy import SQLAlchemy

__all__ = ["ActorRequiredError", "ActorResolver", "Auditstream", "ContextResolver"]

ActorResolver = Callable[[Request], Actor | Mapping[str, object] | None]
"""Returns the actor of a request, or `None` when it has none."""
ContextResolver = Callable[[Request], Context | Mapping[str, object] | None]
"""Returns the context of a request; only called when the request has an actor."""

F = TypeVar("F", bound=Callable[..., Any])

_EXTENSION: Final = "auditstream"
_TOKEN: Final = "_auditstream_token"

_PENDING: Final = object()

# In the context the middleware made for a request: `_PENDING`, then the request object that
# Flask dispatches there. Flask sends `request_started` from `full_dispatch_request`, before any
# `before_request` function, and never for a request context pushed by hand, so a context pushed
# inside the request (in a view, an error handler) is never taken for it, even when an earlier
# `before_request` function stopped the request before the extension's hook.
_middleware_request: contextvars.ContextVar[object] = contextvars.ContextVar(
    "auditstream_flask_middleware_request", default=None
)


class ActorRequiredError(InvalidActorError):
    """`required` is set, the view is not exempt, and the resolver returned `None`.

    The view does not run. Flask answers 401 Unauthorized; the application can render it with
    `errorhandler(ActorRequiredError)` or `errorhandler(401)`. The default answer has no
    `WWW-Authenticate` header (RFC 9110, 15.5.2): the scheme is the application's, so add it in
    such a handler.

    Deviation from DESIGN 1.7, which also lists werkzeug's `Unauthorized` as a base: both bases
    define `code`, read by Flask and werkzeug as the HTTP status (401) and by `AuditstreamError`
    as the error code ("INVALID_ACTOR"). With both bases Flask answers the status
    "0 INVALID_ACTOR" and never calls an `errorhandler(401)` (shown by
    `test_unauthorized_as_a_base_breaks_the_401` in tests/unit/test_flask.py). So the error keeps
    the SDK's `code`, carries the HTTP status as `status_code`, and `init_app` registers a
    handler that renders it as werkzeug's 401.
    """

    status_code: Final = 401

    def __init__(self, message: str = "an actor is required here and the resolver returned None"):
        super().__init__(message)


@final
class _ContextIterable:
    """A WSGI response iterable whose iteration and `close()` run in the request's context."""

    __slots__ = ("_ctx", "_iterator", "_result")

    def __init__(self, ctx: contextvars.Context, result: Iterable[bytes]) -> None:
        self._ctx = ctx
        self._result = result
        self._iterator: Iterator[bytes] | None = None

    def __iter__(self) -> Iterator[bytes]:
        return self

    def __next__(self) -> bytes:
        if self._iterator is None:
            self._iterator = self._ctx.run(iter, self._result)
        return self._ctx.run(next, self._iterator)

    def close(self) -> None:
        close = getattr(self._result, "close", None)
        if close is not None:
            self._ctx.run(close)


@final
class _Middleware:
    """Runs each request, and its response iterable, in a fresh copy of the current context."""

    __slots__ = ("wsgi_app",)

    def __init__(self, wsgi_app: WSGIApplication) -> None:
        self.wsgi_app = wsgi_app

    def __call__(self, environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        ctx = contextvars.copy_context()
        result = ctx.run(self._start, environ, start_response)
        file_wrapper = environ.get("wsgi.file_wrapper")
        # The server may send it with sendfile; it runs no application code. A server whose
        # file_wrapper is a factory, not a class, gets the result wrapped: still correct, only
        # without sendfile.
        if isinstance(file_wrapper, type) and isinstance(result, file_wrapper):
            return result
        return _ContextIterable(ctx, result)

    def _start(self, environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        # A scope left in the worker's base context must not reach the request.
        _current.set(None)
        _middleware_request.set(_PENDING)
        return self.wsgi_app(environ, start_response)


@dataclass(frozen=True, slots=True)
class _Settings:
    actor: ActorResolver
    context: ContextResolver | None
    required: bool
    exempt: set[Callable[..., Any]]
    static_view: Callable[..., Any] | None


@final
class Auditstream:
    """The Flask extension: `Auditstream(app, actor=...)`, or `Auditstream(actor=...)` and then
    `init_app(app)` for each application.

    - `actor(request)` returns the request's `Actor` (or its JSON mapping), or `None`. Its
      exceptions propagate unchanged; an invalid actor raises `InvalidActorError` (a 500).
    - `context(request)` returns the request's `Context`, or `None` (the default: no request
      ID, IP or user agent is recorded unless the application provides it).
    - `required=True` denies a request without an actor on a view that is not exempt with
      `ActorRequiredError` (401) just before the view runs, after the blueprint
      `before_request` functions. Static files are exempt.
    - `sqlalchemy=db`, a Flask-SQLAlchemy extension already initialized on the app: every
      engine of `db` for the app is instrumented (`postgresql+psycopg` or `+psycopg2` only).
    """

    __slots__ = ("_actor", "_context", "_db", "_exempt", "_required")

    def __init__(
        self,
        app: Flask | None = None,
        *,
        actor: ActorResolver | None = None,
        context: ContextResolver | None = None,
        required: bool = False,
        sqlalchemy: SQLAlchemy | None = None,
    ) -> None:
        self._actor = actor
        self._context = context
        self._required = required
        self._db = sqlalchemy
        self._exempt: set[Callable[..., Any]] = set()
        if app is not None:
            self.init_app(app)

    def init_app(
        self,
        app: Flask,
        *,
        actor: ActorResolver | None = None,
        context: ContextResolver | None = None,
        required: bool | None = None,
        sqlalchemy: SQLAlchemy | None = None,
    ) -> None:
        """Set up `app`; the keywords given here replace those of the constructor for it."""
        if _EXTENSION in app.extensions:
            raise RuntimeError("Auditstream is already initialized on this application")
        resolver = actor if actor is not None else self._actor
        if resolver is None:
            raise TypeError("Auditstream needs an `actor` resolver")
        db = sqlalchemy if sqlalchemy is not None else self._db
        if db is not None:
            # Before the app is set up: an error leaves it without the extension.
            _instrument_engines(app, db)
        settings = _Settings(
            actor=resolver,
            context=context if context is not None else self._context,
            required=self._required if required is None else required,
            exempt=self._exempt,
            # Flask's own static view, made by Flask.__init__; any other view named `static`
            # (no static folder, a blueprint view) is not exempt.
            static_view=app.view_functions.get("static") if app.has_static_folder else None,
        )
        app.extensions[_EXTENSION] = settings
        app.wsgi_app = _Middleware(app.wsgi_app)  # type: ignore[method-assign]
        request_started.connect(_claim_request, app)
        app.before_request(_open_scope)
        app.dispatch_request = _dispatch_with_scope(app.dispatch_request)  # type: ignore[method-assign]
        # First in the lists: teardown functions run in reverse order, so the application's own,
        # registered before or after, still run under the scope.
        app.teardown_request_funcs.setdefault(None, []).insert(0, _close_manual_scope)
        app.teardown_appcontext_funcs.insert(0, _close_deferred_scope)
        # Only when the application has none yet: one it registers later replaces this one.
        if ActorRequiredError not in app.error_handler_spec[None][None]:
            app.register_error_handler(ActorRequiredError, _unauthorized)

    def exempt(self, view: F) -> F:
        """Decorator: `view` runs without an actor even when `required` is set.

        The exemption covers this very function, on the apps of this extension only, and no
        function made from it: put `@ext.exempt` right under the route decorator and every
        other decorator below it (with `add_url_rule`, `view_func=ext.exempt(decorated)`). A
        decorator above it registers another function, which is not exempt, so the endpoint
        answers 401 without an actor: it fails closed, on the first request. An endpoint built
        from an exempt view (`admin_only(health)`) is never exempt by accident."""
        self._exempt.add(view)
        return view


def _instrument_engines(app: Flask, db: SQLAlchemy) -> None:
    # Flask-SQLAlchemy 3 creates the app's engines in `db.init_app(app)` and registers itself
    # as app.extensions["sqlalchemy"]; before that there is nothing to instrument.
    if app.extensions.get("sqlalchemy") is not db:
        raise RuntimeError(
            "Auditstream(sqlalchemy=db) needs db.init_app(app) first: initialize Auditstream "
            "after Flask-SQLAlchemy, with the SQLAlchemy instance initialized on this app"
        )
    from auditstream.sqlalchemy import (  # noqa: PLC0415 (only with SQLAlchemy)
        _check_engine,
        instrument_engine,
    )

    with app.app_context():
        engines = list(db.engines.values())
    # Every engine is checked before any is instrumented: a refused app keeps none audited.
    for engine in engines:
        _check_engine(engine)
    for engine in engines:
        instrument_engine(engine)


def _is_exempt(app: Flask, settings: _Settings) -> bool:
    if request.routing_exception is not None:
        return True  # no view runs: the redirect, 404 or 405 is answered as it is
    endpoint = request.endpoint
    if endpoint is None:
        return False
    rule = request.url_rule
    if request.method == "OPTIONS" and getattr(rule, "provide_automatic_options", False):
        return True  # Flask answers it without the view; CORS preflights carry no credentials
    view = app.view_functions.get(endpoint)
    if view is None:
        return False
    if view is settings.static_view or _is_blueprint_static(view):
        return True
    # By identity: a function made from an exempt view (`functools.wraps` copies attributes)
    # is not exempt.
    return view in settings.exempt


def _is_blueprint_static(view: Callable[..., Any]) -> bool:
    owner = getattr(view, "__self__", None)
    return (
        isinstance(owner, Blueprint) and owner.has_static_folder and view == owner.send_static_file
    )


def _claim_request(_sender: Flask, **_extra: object) -> None:
    if _middleware_request.get() is _PENDING:
        _middleware_request.set(request_ctx.request)


def _open_scope() -> None:
    settings: _Settings = current_app.extensions[_EXTENSION]
    actor = settings.actor(request)
    # Without an actor, `required` is checked just before the view (`_dispatch_with_scope`):
    # blueprint `before_request` functions, which may authenticate, run after this one.
    _set_scope(settings, actor)


def _dispatch_with_scope(dispatch: Callable[[], Any]) -> Callable[[], Any]:
    @functools.wraps(dispatch)
    def dispatch_request() -> Any:
        if _current.get() is None:
            # No scope yet: the resolver may now see what blueprint hooks authenticated (F-062).
            settings: _Settings = current_app.extensions[_EXTENSION]
            actor = settings.actor(request)
            if actor is None and settings.required and not _is_exempt(current_app, settings):
                raise ActorRequiredError()
            if actor is not None:
                _set_scope(settings, actor)
        return dispatch()

    return dispatch_request


def _set_scope(settings: _Settings, actor: Actor | Mapping[str, object] | None) -> None:
    if _middleware_request.get() is request_ctx.request:
        # The request the middleware started, in its own context: no scope to reset, and the
        # scope stays for the response iterable, up to close(). Without an actor the scope is
        # cleared, as on the manual path: a hook run again must not keep an earlier actor (S-092).
        _current.set(None if actor is None else _build(settings, actor))
        return
    # A request context pushed by hand (a test_request_context, or one inside a request): its
    # scope, or its lack of one, is reset by its teardown, as it would outlive it in the
    # caller's context. The token goes on the `RequestContext` object, not on the request, which
    # its copies (`copy_current_request_context`) share: only the context that set it resets it.
    # The scope may be set twice (preprocess_request called again, or a scope opened only before
    # the view): the first token is kept, so teardown restores what was there before the context.
    # If an application teardown function raises before this one runs (it runs last), Flask
    # stops its teardown and the scope stays.
    scope = None if actor is None else _build(settings, actor)
    token = _current.set(scope)
    ctx = _request_context()
    if getattr(ctx, _TOKEN, None) is None:
        setattr(ctx, _TOKEN, token)


def _request_context() -> RequestContext:
    # The object behind Flask's proxy (typed as the context itself), the same in every function
    # of one context and distinct for each of its copies.
    return request_ctx._get_current_object()  # type: ignore[attr-defined,no-any-return]


def _build(settings: _Settings, actor: Actor | Mapping[str, object]) -> Scope:
    context = settings.context(request) if settings.context is not None else None
    return Scope.build(actor, context)


def _close_manual_scope(_error: BaseException | None) -> None:
    ctx = _request_context()
    token: contextvars.Token[Scope | None] | None = getattr(ctx, _TOKEN, None)
    if token is None:
        return
    delattr(ctx, _TOKEN)
    owned = _owned_app_context(ctx)
    if owned is None:
        _current.reset(token)
    else:
        # Its teardown_appcontext functions run next: under the scope, as on the middleware path.
        setattr(owned, _TOKEN, token)


def _owned_app_context(ctx: RequestContext) -> AppContext | None:
    """The app context that popping `ctx` pops, if any: the one `ctx` pushed itself (none when
    pushed inside a request of the same app, whose app context it shares)."""
    current: AppContext = app_ctx._get_current_object()  # type: ignore[attr-defined]
    if current is cast("object", ctx):  # one object for both contexts
        return current
    # Flask 3.0 and 3.1: the last entry is (request token, app context pushed or None).
    pushed = getattr(ctx, "_cv_tokens", None)
    entry = pushed[-1] if isinstance(pushed, list) and pushed else None
    return current if isinstance(entry, tuple) and entry[-1] is current else None


def _close_deferred_scope(_error: BaseException | None) -> None:
    ctx = app_ctx._get_current_object()  # type: ignore[attr-defined]
    token: contextvars.Token[Scope | None] | None = getattr(ctx, _TOKEN, None)
    if token is not None:
        delattr(ctx, _TOKEN)
        _current.reset(token)


def _unauthorized(error: ActorRequiredError) -> Any:
    # A 401 handler of the application renders it; otherwise werkzeug's 401 page.
    return current_app.handle_http_exception(Unauthorized(description=str(error)))
