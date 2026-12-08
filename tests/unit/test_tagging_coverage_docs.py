"""What is tagged and what is prepared is documented where a user looks (item 308-17, audit
findings F-030, F-035, F-029): the README, the `auditstream` module docstring, the `tag_sql` and
`retag_sql` docstrings and the prepared statement paragraphs. The integration tests
`test_proof_f035_uninstrumented_scope.py`, `test_proof_f030_tag_sql_unprepared.py` and
`test_proof_f029_prepare_counters.py` pin the behaviour these docs describe."""

from __future__ import annotations

from pathlib import Path

import auditstream
import auditstream.psycopg as ap
from auditstream import transport

ROOT = Path(__file__).resolve().parents[2]
README = (ROOT / "README.md").read_text(encoding="utf-8")
SQLALCHEMY = (ROOT / "docs" / "sqlalchemy.md").read_text(encoding="utf-8")


def flat(text: str | None) -> str:
    return " ".join((text or "").replace("``", "`").split())


def section(text: str, title: str) -> str:
    parts = text.split(f"\n## {title}\n", 1)
    return parts[1].split("\n## ", 1)[0] if len(parts) == 2 else ""


def test_f035_only_audited_connections_carry_the_actor() -> None:
    for name, text in (("README", README), ("auditstream", auditstream.__doc__)):
        doc = flat(text)
        assert (
            "Only statements sent through `auditstream.psycopg`, `auditstream.psycopg2` or an"
            " instrumented SQLAlchemy engine carry the actor." in doc
        ), name
        assert (
            "asyncpg, pg8000 and connections that the SDK did not create or instrument are not"
            " supported yet" in doc
        ), name
        assert "record a NULL actor" in doc, name


def test_f035_the_scope_example_names_the_condition() -> None:
    scopes = flat(section(README, "Scopes"))
    assert "statements sent here carry this actor" not in scopes
    assert "statements sent here through an audited connection carry this actor" in scopes


def test_f030_tagged_text_must_be_sent_unprepared() -> None:
    docs = {
        "README": flat(section(README, "What is tagged")),
        "auditstream": flat(auditstream.__doc__),
        "tag_sql": flat(transport.tag_sql.__doc__),
        "retag_sql": flat(transport.retag_sql.__doc__),
    }
    for name, doc in docs.items():
        assert "unprepared" in doc, name
    for name in ("README", "tag_sql", "retag_sql"):
        assert "`AuditConnection` or an instrumented connection" in docs[name], name
        assert "`prepare_threshold=None`" in docs[name], name
        assert "`prepare=False` covers `execute` only" in docs[name], name
        assert "`executemany` prepares past `prepare_threshold`" in docs[name], name
        assert "asyncpg's statement cache" in docs[name], name
        assert "named prepared statement" in docs[name], name


def test_f029_never_prepared_mentions_the_prepare_counters() -> None:
    docs = {
        "README": flat(section(README, "psycopg 3")),
        "docs/sqlalchemy.md": flat(section(SQLALCHEMY, "Prepared statements and PgBouncer")),
        "auditstream.psycopg": flat(ap.__doc__),
    }
    for name, doc in docs.items():
        assert "still fills psycopg's prepare counters" in doc, name
        assert "`prepared_max`" in doc, name
        assert "prepared later or never" in doc, name
    assert "untagged statements are prepared as usual" not in flat(SQLALCHEMY)
    for name in ("README", "docs/sqlalchemy.md"):
        assert "`max_prepared_statements`" in docs[name], name
