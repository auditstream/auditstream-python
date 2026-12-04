"""F-051: every actor field travels in the SQL text, so a database-side reader of statement
text (threat model attacker 5) reads it; the SDK's docs must say an actor carries opaque
identifiers only (spec/actor.md, "Privacy rule (IDs only)")."""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from pathlib import Path

import psycopg

from auditstream import audit
from auditstream.psycopg import AuditConnection
from tests.support import db
from tests.support.db import Database

ROOT = Path(__file__).resolve().parents[2]
DOCS = (ROOT / "README.md", ROOT / "docs" / "flask.md")
TAG = re.compile(r"/\*auditstream='([A-Za-z0-9_-]+)'\*/")
PERSONAL = {"type": "user", "id": "alice@example.com", "name": "Alice Example"}


def decode(tag: str) -> dict[str, object]:
    decoded: dict[str, object] = json.loads(base64.urlsafe_b64decode(tag + "=" * (-len(tag) % 4)))
    return decoded


def actor_seen_by_monitor(database: Database) -> dict[str, object]:
    """Run a scoped statement as the app; read it from pg_stat_activity as a role that only
    has pg_read_all_stats, on its own direct connection."""
    with db.connect(database.direct_dsn, autocommit=True) as admin:
        admin.execute("DROP ROLE IF EXISTS f051_monitor")
        admin.execute("CREATE ROLE f051_monitor LOGIN IN ROLE pg_read_all_stats")
    errors: list[BaseException] = []

    def app() -> None:
        try:
            with (
                AuditConnection.connect(database.dsn, autocommit=True) as conn,
                audit.scope(PERSONAL),
            ):
                conn.execute("SELECT pg_sleep(3)", prepare=False)
        except BaseException as error:  # re-raised by the test thread
            errors.append(error)

    try:
        worker = threading.Thread(target=app)
        worker.start()
        monitor_dsn = psycopg.conninfo.make_conninfo(database.direct_dsn, user="f051_monitor")
        found: list[str] = []
        with db.connect(monitor_dsn, autocommit=True) as monitor:
            deadline = time.monotonic() + 3
            while not found and time.monotonic() < deadline:
                for (query,) in monitor.execute(
                    "SELECT query FROM pg_stat_activity WHERE query LIKE 'SELECT pg_sleep(3)%'"
                ).fetchall():
                    found += TAG.findall(query)
                time.sleep(0.05)
        worker.join()
        assert not errors, errors
        assert found, "the scoped statement was not seen in pg_stat_activity"
        return decode(found[0])
    finally:
        with db.connect(database.direct_dsn, autocommit=True) as admin:
            admin.execute("DROP ROLE IF EXISTS f051_monitor")


def test_docs_warn_that_actor_fields_are_readable_in_statement_text(database: Database) -> None:
    # The exposure is real: a pg_read_all_stats role decodes the actor, email and name.
    seen = actor_seen_by_monitor(database)
    assert seen["id"] == "alice@example.com"
    assert seen["name"] == "Alice Example"
    # So the docs must relay spec/actor.md's privacy rule and say where the tag is readable.
    text = "\n".join(p.read_text(encoding="utf-8") for p in DOCS).lower()
    missing = [
        word
        for word in (
            "opaque identifiers",
            "pg_stat_activity",
            "pg_stat_statements",
            "server log",
            "pgbouncer log",
            "opt-in",
        )
        if word not in text
    ]
    assert not missing, f"README.md and docs/flask.md never mention: {missing}"
