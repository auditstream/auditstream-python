# SQLAlchemy example

One order of `public.shop_order`, written by four actors through an audited SQLAlchemy engine,
then its history read back from `auditstream.changes`:

- an ORM insert as `usr_alice`, committed inside her scope;
- an ORM update in a transaction with a savepoint (`begin_nested()`) as `usr_bob`;
- a Core update as the agent `agt_billing` acting on behalf of `usr_alice`;
- a Core update outside any scope, recorded with a `NULL` actor.

See [docs/sqlalchemy.md](../../docs/sqlalchemy.md) for the integration itself.

## Run it

You need PostgreSQL 15 or newer, the [`auditstream` CLI](https://auditstream.dev/docs/getting-started/)
and Python 3.11 or newer.

1. Create the table and install capture on it, on a direct (not pooled) connection as a role
   that may install it:

   ```sh
   export DATABASE_URL="postgresql://postgres@localhost/shop"
   psql "$DATABASE_URL" -f schema.sql
   auditstream init --migrations sql --table public.shop_order --dry-run | psql "$DATABASE_URL"
   ```

2. Install the SDK with SQLAlchemy and a driver, and run the example. A plain `postgresql://`
   URL uses psycopg 3; `postgresql+psycopg2://` uses psycopg2 (install `psycopg2-binary`).

   ```sh
   pip install "auditstream[sqlalchemy,psycopg]"
   python app.py
   ```

It prints the order's history:

```text
order 1
INSERT comment {"id": "usr_alice", "type": "user"}
UPDATE comment {"id": "usr_bob", "type": "user"}
UPDATE comment {"id": "usr_bob", "type": "user"}
UPDATE comment {"id": "agt_billing", "onBehalfOf": {"id": "usr_alice", "type": "user"}, "type": "ai_agent"}
UPDATE -       NULL
```

Bob's transaction writes twice: the status change is flushed when the savepoint begins, the new
total when it is released. Each statement carries the actor in a trailing comment, and the
triggers record it with the source `comment`.
