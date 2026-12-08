"""The writes made outside the tagged statement are documented where a user looks (item 308-8,
audit findings F-024, F-025, F-032): the README, docs/sqlalchemy.md and the driver docstrings.
spec/transport.md ("Adapters") asks an adapter that does not tag some kind of call to document
it; `tests/integration/test_untagged_write_paths.py` pins what these docs say."""

from __future__ import annotations

from pathlib import Path

import auditstream.psycopg as ap
import auditstream.psycopg2 as ap2

ROOT = Path(__file__).resolve().parents[2]
README = (ROOT / "README.md").read_text(encoding="utf-8")
SQLALCHEMY = (ROOT / "docs" / "sqlalchemy.md").read_text(encoding="utf-8")


def section(text: str, title: str) -> str:
    parts = text.split(f"\n## {title}\n", 1)
    return parts[1].split("\n## ", 1)[0] if len(parts) == 2 else ""


def flat(text: str | None) -> str:
    return " ".join((text or "").split())


DOCS = {
    "README": flat(section(README, "Writes that carry no tag")),
    "docs/sqlalchemy.md": flat(section(SQLALCHEMY, "Not tagged")),
    "auditstream.psycopg": flat(ap.__doc__),
    "auditstream.psycopg2": flat(ap2.__doc__),
}


def test_f025_no_doc_says_that_the_driver_commit_writes_nothing() -> None:
    for text in (README, SQLALCHEMY, ap.__doc__ or "", ap2.__doc__ or ""):
        assert "write nothing" not in flat(text)
        assert "write no rows" not in flat(text)


def test_f025_deferred_triggers_at_commit_are_documented() -> None:
    for name, text in DOCS.items():
        assert "Deferred constraint triggers" in text or "deferred constraint triggers" in text, (
            name
        )
        assert "COMMIT" in text, name


def test_f024_withhold_cursors_write_at_commit_or_declare() -> None:
    for name, text in DOCS.items():
        assert "WITH HOLD" in text, name
        assert "DECLARE" in text, name
        assert "autocommit" in text, name
        assert "can only come from functions run by a later" not in text, name


def test_f032_fetch_driven_writes_and_the_set_config_remedy_are_documented() -> None:
    for name, text in DOCS.items():
        assert "FETCH" in text, name
        assert "SET_CONFIG_SQL" in text, name
    for name in ("README", "docs/sqlalchemy.md"):
        assert "stream_results" in DOCS[name], name
        assert "yield_per" in DOCS[name], name
