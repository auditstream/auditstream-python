"""F-009 (item 308-27): the README, docs/sqlalchemy.md, the `SET_CONFIG_SQL` docstring and the
driver module docstrings say that it fixes the actor until the transaction ends, a savepoint
rollback or another `SET_CONFIG_SQL`, nested scopes and other users of the connection included,
as spec/transport.md "Resolution precedence" makes it (set_config before the comment).
`tests/integration/test_set_config_scope.py` pins the behavior these docs describe."""

from __future__ import annotations

from pathlib import Path

import pytest

import auditstream.psycopg as ap
import auditstream.psycopg2 as ap2
import auditstream.sqlalchemy as asa

ROOT = Path(__file__).resolve().parents[2]
UNTIL = "until the transaction ends, a savepoint rollback or another `SET_CONFIG_SQL`"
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
    assert WHO in DOCS[name]
    assert "savepoint rollback" in DOCS[name]


def test_f009_readme_says_it_next_to_the_scopes_and_in_untagged_writes() -> None:
    readme = DOCS["README.md"]
    assert readme.count(UNTIL) == 2  # "Scopes" and "Writes that carry no tag"
    assert readme.count(WHO) == 2
    assert "nested scopes replace it until they exit, unless SET_CONFIG_SQL ran" in readme
