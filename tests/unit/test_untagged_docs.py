"""The two untagged cursor cases of item 308-7 are documented where a user looks: the README,
the module docstrings and `instrument()` (audit findings F-008 and F-022). spec/transport.md
("Adapters") asks an adapter that does not tag some kind of call to document it."""

from __future__ import annotations

from pathlib import Path

import auditstream.psycopg as ap
import auditstream.psycopg2 as ap2

README = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")


def section(title: str) -> str:
    return README.split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0]


def flat(text: str | None) -> str:
    return " ".join((text or "").split())


def test_f008_a_directly_constructed_cursor_is_documented_as_not_tagged() -> None:
    for text, constructed in (
        (section("psycopg 3"), "ClientCursor(conn)"),
        (section("psycopg2"), "extensions.cursor(conn)"),
        (ap.__doc__, "ClientCursor(conn)"),
        (ap2.__doc__, "extensions.cursor(conn)"),
        (ap.instrument.__doc__, "ClientCursor(conn)"),
        (ap2.instrument.__doc__, "extensions.cursor(conn)"),
    ):
        assert constructed in flat(text)
        assert "audited_cursor_class(" in flat(text)


def test_f022_a_later_cursor_factory_on_a_pooled_connection_is_documented() -> None:
    for text in (section("psycopg 3"), section("psycopg2"), ap.__doc__, ap2.__doc__):
        assert "later borrowers" in flat(text)
    assert "later borrowers" in flat(ap.instrument.__doc__)
    assert "later borrowers" in flat(ap2.instrument.__doc__)


def test_f022_the_pool_example_does_not_offer_configure_instrument_as_an_equivalent() -> None:
    for text in (section("psycopg 3"), ap.__doc__ or ""):
        assert "# or configure=instrument" not in text
        assert "connection_class=AuditConnection" in text
