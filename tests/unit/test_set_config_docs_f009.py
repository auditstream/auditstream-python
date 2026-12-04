"""F-009 (item 308-27): every place that documents `SET_CONFIG_SQL` says that it fixes the actor
for the rest of the transaction, nested scopes and other users of the connection included, as
spec/transport.md "Resolution precedence" makes it (set_config before the comment).
`tests/integration/test_set_config_scope.py` pins the behavior these docs describe."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def flat(text: str) -> str:
    return " ".join(text.split())


def test_f009_set_config_docs_say_it_overrides_nested_scopes_and_other_users() -> None:
    readme = flat((ROOT / "README.md").read_text(encoding="utf-8"))
    sqlalchemy = flat((ROOT / "docs" / "sqlalchemy.md").read_text(encoding="utf-8"))
    scope_py = flat((ROOT / "src" / "auditstream" / "_scope.py").read_text(encoding="utf-8"))
    rule = "nested scopes and other users of the connection included"
    assert readme.count(rule) == 1  # next to `audit.set_config_value()` in "Scopes"
    assert "`COMMIT`, nested scopes and other users of the connection included" in readme
    assert "`COMMIT`, nested scopes and other users of the connection included" in sqlalchemy
    assert rule in scope_py
    assert "nested scopes replace it until they exit, unless SET_CONFIG_SQL ran" in readme
