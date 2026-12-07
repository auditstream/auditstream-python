# Flask

`auditstream.flask` sets the actor once per request: the application gives a resolver, and the
`Auditstream` extension opens the actor scope for each request and closes it when the request
ends, on errors and streamed responses too. Every audited statement the request sends carries
its actor (see [docs/sqlalchemy.md](sqlalchemy.md)). A runnable example is in
[`examples/flask/`](../examples/flask/).

## Install

```sh
pip install "auditstream-sdk[flask,sqlalchemy,psycopg]" Flask-SQLAlchemy
```

Flask 3.0 or newer. Use psycopg 3 or psycopg2, directly or through Flask-SQLAlchemy.

## Set up

```python
from auditstream import Context, safe_request_id
from auditstream.flask import Auditstream


def request_actor(request):
    user = current_user_of(request)  # your authentication
    return None if user is None else {"type": "user", "id": user.id}


def request_context(request):
    return Context(request_id=safe_request_id(request.headers.get("X-Request-Id")))


db.init_app(app)  # Flask-SQLAlchemy first
ext = Auditstream(app, actor=request_actor, context=request_context, required=True, sqlalchemy=db)
```

Or `ext = Auditstream(actor=...)`, then `ext.init_app(app)` in an application factory; keywords
given to `init_app` replace the constructor's for that app.

- `actor(request)` returns an `Actor`, its JSON mapping, or `None` for a request without an
  actor. It runs in an app-level `before_request` function appended after those already
  registered, so initialize `Auditstream` after the authentication extensions it reads.
  `before_request` functions registered before the extension, `request_started` receivers and
  URL value preprocessors run before it, so their writes carry no actor. An authentication hook
  that also updates `user.last_seen` records that write with no actor; open
  `audit.scope(actor)` around such a write to attribute it. Flask runs blueprint
  `before_request` functions after every app-level one: when the resolver returned `None`
  there, it is called again just before the view, after the blueprint hooks, and the scope
  opens then. So authentication in a blueprint hook gives the actor to the view, but every
  blueprint `before_request` function, the authenticating one included, writes with no actor.
- `context(request)` returns a `Context` or `None` (the default: nothing is recorded). It runs
  only when there is an actor. Pass client-supplied IDs through `safe_request_id`: an unsafe one
  would make the request fail.
- Exceptions of the resolvers propagate unchanged. An invalid actor raises `InvalidActorError`,
  a 500: a programming error, not a client error. A fraction or an integer beyond `2**53 - 1` in
  an unknown key is invalid, see
  [Numbers in unknown keys](../README.md#numbers-in-unknown-keys).

### What the tag reveals

What the resolvers return is readable, base64url-decoded, by whoever reads statement text:
`pg_stat_activity`, the PostgreSQL server logs, `pg_stat_statements` (the first sample of a
statement, shown for every later actor) and PgBouncer logs. Return opaque identifiers only
(`spec/actor.md`): the user's ID, never their email address or name, in `id`, `tenant` and
`extra`. `ip` and `userAgent` are opt-in: the extension never records them, and
`request.remote_addr` or the `User-Agent` header goes in `Context` only where that exposure is
accepted. See [What the tag reveals](../README.md#what-the-tag-reveals).

## Requiring an actor

With `required=True`, a request without an actor raises `ActorRequiredError` just before the
view runs, after the app and blueprint `before_request` functions, and Flask answers 401. Render it with `errorhandler(ActorRequiredError)` or
`errorhandler(401)`; the default answer has no `WWW-Authenticate` header, since the scheme is the
application's, so add it there.

Not denied: views marked with `ext.exempt`, Flask's static views, automatic `OPTIONS` answers
(CORS preflights), and routing errors (404, 405, trailing-slash redirects), where no view runs.
An exemption covers the very function `ext.exempt` returned, on the apps of the extension that
made it, and no function built from it: an endpoint registered as `admin_only(health)` is not
exempt, even when `admin_only` uses `functools.wraps`. So put `@ext.exempt` right under the route
decorator, with every other decorator below it; with `add_url_rule`, pass
`view_func=ext.exempt(decorated)`. A decorator above `@ext.exempt` registers another function,
which is not exempt: the endpoint answers 401 without an actor, so the mistake fails closed and
shows on the first request.

```python
@app.get("/health")
@ext.exempt
@cache_control(max_age=60)  # other decorators go below
def health():
    return "ok"
```

## How long the scope lasts

The extension wraps `app.wsgi_app`: each request runs in a fresh copy of the worker's
`contextvars` context, with no scope, so it never inherits another request's actor. The scope
lasts until the server closes the response: streamed responses write with the request's actor,
with or without `stream_with_context`. Error handlers, `teardown_request` and
`teardown_appcontext` functions run under it too.
Calling `app.preprocess_request()` again inside a request resolves the actor again: if the
resolver then returns `None`, the request goes on without a scope, as in a context pushed by hand.

A request context pushed by hand (`app.test_request_context()`, or one pushed inside a request)
runs no `before_request` function, so it opens no scope by itself (see
[Outside requests](#outside-requests)). Once `app.preprocess_request()` runs in it, it gets its
own scope, reset when the context is popped, after its `teardown_request` functions and the
`teardown_appcontext` functions of the app context it pushed, so they run under it as on a
served request. If an application teardown function raises, Flask stops the teardown and that
reset does not run.

A copy made with `copy_current_request_context` does not carry the scope. It opens no scope and
never resets the scope of the context it copies: the function sees `flask.request`, but runs
under the scope current where it is called. A new thread or greenlet starts with no scope, so
its writes carry no actor. Bind the function inside the request, then copy it:

```python
from threading import Thread

import gevent
from flask import copy_current_request_context

from auditstream import audit

Thread(target=copy_current_request_context(audit.bind(send_receipt))).start()
gevent.spawn(copy_current_request_context(audit.bind(send_receipt)))
```

Work that outlives the request's code runs under the scope current where it runs (see
[Threads and pools](sqlalchemy.md#threads-and-pools)):

- Submit work to an executor as `audit.bind(fn)`. With Python 3.14 `thread_inherit_context`
  (the default of free-threaded builds), a worker thread keeps the scope of the request that
  started it, and runs every unbound job of later requests as that request's actor.
- Generator cleanup runs under the scope current where the generator is closed or collected,
  which may be another request's: close such generators inside the request
  (`contextlib.closing`).
- Open a psycopg pool at startup, outside any scope, not lazily in the first request: its
  workers keep the context they started in and run `configure` there.

## Async views

Flask runs async views (`flask[async]`) through asgiref, which copies the request's context, so
the view and the tasks it starts see the request's scope, with sync and async drivers alike.
They run on the Werkzeug server and the gunicorn `sync` and `gthread` workers. Async views are
not supported under the gevent worker: there asgiref hangs or fails ("You cannot use AsyncToSync
in the same thread as an async event loop"), with or without Auditstream. Use sync views under
gevent.

## Workers

The Werkzeug server, gunicorn `sync`, `gthread` and `gevent` workers are supported: each request
runs in its own context, threads are reused safely, and each greenlet has its own context.
Async views are not supported under the gevent worker (see [Async views](#async-views)). Under
gevent:

- psycopg 3 detects gevent's patching when it is imported, so import it after the patching: do
  not use `gunicorn --preload` with an application that imports psycopg in the master, or set
  `PSYCOPG_WAIT_FUNC`.
- psycopg2 needs `psycogreen`: call `psycogreen.gevent.patch_psycopg()` in each worker, for
  example in `create_app()` or a `post_fork` hook.

## Outside requests

The scope opens only for a request that Flask dispatches. CLI commands (`@app.cli.command`,
`flask db upgrade`), scripts and background jobs that push `app.app_context()`, and an
`app.test_request_context()` pushed by hand run no `before_request` function: their writes carry
no actor. Open the scope yourself, with an actor of type `system` or `service`:

```python
from auditstream import Actor, audit


@app.cli.command("close-stale-invoices")
def close_stale_invoices():
    with audit.scope(Actor.system("close-stale-invoices")):
        close_invoices_older_than(days=90)


with audit.scope(Actor.service("billing-worker")), app.app_context():
    run_billing()
```

In a test, `app.test_client()` dispatches requests, so they get their scope. Under
`app.test_request_context()`, call `app.preprocess_request()` to resolve the actor as a served
request does, or open `audit.scope(...)` around the code under test.

## Flask-SQLAlchemy and Flask-Migrate

`sqlalchemy=db` instruments every engine of `db` for the app, binds included. Initialize
`Auditstream` after `db.init_app(app)`; otherwise it raises `RuntimeError`. An app with an
engine or bind on another dialect than `postgresql+psycopg` or `postgresql+psycopg2` (a SQLite
cache, say) is refused with `UnsupportedDriverError`: every engine is checked first, so nothing
is instrumented then, and the app is left without the extension. Flask-SQLAlchemy's
session is scoped to the app context, so requests never share one; flush or commit inside the
request. Writes that deferred constraint triggers make at that commit carry no tag: see "Not
tagged" in [docs/sqlalchemy.md](sqlalchemy.md) for `SET_CONFIG_SQL`.

`auditstream init --migrations alembic --table public.invoice --out migrations/versions` (CLI
0.2.7 or later) writes an Alembic revision next to Flask-Migrate's own, on its current head.
`flask db upgrade` applies
it; it runs outside any request, so its statements carry no actor (see
[Outside requests](#outside-requests)).
