# Flask example

A small order service on Flask and Flask-SQLAlchemy. The `Auditstream` extension resolves each
request's actor from its bearer token and writes the request's rows of `public.shop_order` with
it; `required=True` answers 401 to a request without one, and `/health` is exempt.

See [docs/flask.md](../../docs/flask.md) for the extension itself.

## Run it

You need PostgreSQL 15 or newer, the [`auditstream` CLI](https://auditstream.dev/docs/getting-started/)
and Python 3.11 or newer.

1. On a direct (not pooled) connection as a role that may install capture, create the
   application role `app_user` (a login, not a superuser), the table, with the grants the app
   needs (`schema.sql`), and capture on it. `--app-role app_user` lets `app_user` read the history
   too. Give `app_user` a password or another way to authenticate, as your server requires.

   ```sh
   export DATABASE_URL="postgresql://postgres@localhost/shop"
   psql "$DATABASE_URL" -c "CREATE ROLE app_user LOGIN"
   psql "$DATABASE_URL" -f schema.sql
   auditstream init --migrations sql --table public.shop_order --app-role app_user --dry-run \
     | psql "$DATABASE_URL"
   ```

2. Install the SDK with Flask, Flask-SQLAlchemy and a driver, and run the example as
   `app_user`, not as the superuser of step 1: the history is worth the trust placed in the role
   that writes. A plain `postgresql://` URL uses psycopg 3; `postgresql+psycopg2://` uses
   psycopg2 (install `psycopg2-binary`).

   ```sh
   pip install "auditstream-sdk[flask,sqlalchemy,psycopg]" Flask-SQLAlchemy
   export DATABASE_URL="postgresql://app_user@localhost/shop"
   python app.py
   ```

`python app.py` sends requests through Flask's test client: one without a token, the health
check, an order created by alice, a status change by bob and one by the billing agent acting
for alice. Then it prints the order's history, read from `auditstream.changes`:

```text
without a token: 401
health: 200
order 1
INSERT comment {"id": "usr_alice", "type": "user"}
UPDATE comment {"id": "usr_bob", "type": "user"}
UPDATE comment {"id": "agt_billing", "onBehalfOf": {"id": "usr_alice", "type": "user"}, "type": "ai_agent"}
```

The request without a token wrote nothing: the view did not run. Each statement of a request
carries its actor in a trailing comment, and the triggers record it with the source `comment`,
with the request's `X-Request-Id` in the context.

To serve it instead, run `flask --app app run` and send requests yourself:

```sh
curl -X POST localhost:5000/orders -H "Authorization: Bearer alice-token" \
  -H "Content-Type: application/json" -d '{"customer": "ACME", "total": "120.00"}'
curl -X POST localhost:5000/orders/1/paid -H "Authorization: Bearer bob-token"
curl localhost:5000/orders/1/history -H "Authorization: Bearer bob-token"
```

The history endpoint has no access check, like the rest of this example: any token reads every
writer's actor. A real application authorizes the caller for the order first.
