"""F-009 (item 308-27): the README, docs/sqlalchemy.md, the `SET_CONFIG_SQL` docstring and the
driver module docstrings say that its actor holds until the transaction ends or another
`SET_CONFIG_SQL` runs, nested scopes and other users of the connection included, and that only
a rollback to a savepoint opened before it undoes it, as spec/transport.md "Resolution
precedence" makes it (set_config before the comment). `tests/integration/test_set_config_scope.py`
pins the behavior these docs describe."""

from __future__ import annotations

from pathlib import Path

import pytest

import auditstream.psycopg as ap
import auditstream.psycopg2 as ap2
import auditstream.sqlalchemy as asa

ROOT = Path(__file__).resolve().parents[2]
UNTIL = "until the transaction ends or another `SET_CONFIG_SQL` runs"
SAVEPOINT = "only a rollback to a savepoint opened before it"
WHO = "nested scopes and other users of the connection"


def flat(text: str | None) -> str:
    return " ".join((text or "").split())


DOCS = {
    "README.md": flat((ROOT / "README.md").read_text(encoding="utf-8")),
    "docs/sqlalchemy.md": flat((ROOT / "docs" / "sqlalchemy.md").read_text(encoding="utf-8")),
    "_scope.py": flat((ROOT / "src" / "auditstream" / "_scope.py").read_text(encoding="utf-8")),
    "auditstream.psycopg": flat(ap.__doc__),
    "auditstream.psycopg2": flat(ap2.__doc__),
    "auditstream.sqlalchemy": flat(asa.__doc__),
}


@pytest.mark.parametrize("name", DOCS)
def test_f009_set_config_docs_say_it_overrides_nested_scopes_and_other_users(name: str) -> None:
    assert UNTIL in DOCS[name]
    assert WHO in DOCS[name]
    assert SAVEPOINT in DOCS[name]
    assert "savepoint rollback" not in DOCS[name]  # a savepoint opened after it keeps the actor


def test_f009_readme_says_it_next_to_the_scopes_and_in_untagged_writes() -> None:
    readme = DOCS["README.md"]
    assert readme.count(UNTIL) == 2  # "Scopes" and "Writes that carry no tag"
    assert readme.count(WHO) == 2
    assert readme.count(SAVEPOINT) == 2
    assert "nested scopes replace it until they exit, unless SET_CONFIG_SQL ran" in readme
