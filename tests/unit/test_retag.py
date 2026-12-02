"""`tag_sql` (DESIGN 1.6 and 2.4)."""

from __future__ import annotations

import pytest

from auditstream import Scope
from auditstream.transport import decode_sql, tag_sql

A = Scope.build({"type": "user", "id": "alice"})
B = Scope.build({"type": "user", "id": "bob"})
ENC_A = A.encoded
ENC_B = B.encoded
TP = "/*traceparent='00-ab-cd-01'*/"
UPDATE = "UPDATE invoice SET status = 'paid' WHERE id = 1 RETURNING *"


def count_markers(sql: str) -> int:
    return sql.count("auditstream='")


def records(sql: str, scope: Scope) -> bool:
    """Readers record the actor of `scope` for `sql`."""
    decoded = decode_sql(sql)
    return decoded.actor_source == "comment" and decoded.actor == scope.actor.to_dict()


# tag_sql


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT 1", f"SELECT 1 /*auditstream='{ENC_A}'*/"),
        ("SELECT 1;", f"SELECT 1; /*auditstream='{ENC_A}'*/"),
        ("SELECT 1 -- note", f"SELECT 1 -- note\n/*auditstream='{ENC_A}'*/"),
        ("SELECT 1 -- note\n", f"SELECT 1 -- note\n /*auditstream='{ENC_A}'*/"),
        (f"SELECT 1 {TP}", f"SELECT 1 {TP} /*auditstream='{ENC_A}'*/"),
        ("", f" /*auditstream='{ENC_A}'*/"),
    ],
)
def test_tag_sql_appends(sql: str, expected: str) -> None:
    assert tag_sql(sql, A) == expected
    assert records(expected, A)


def test_tag_sql_without_scope_returns_the_text() -> None:
    assert tag_sql("SELECT 1") == "SELECT 1"
    assert tag_sql("SELECT 1", None) == "SELECT 1"


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT 1 /*auditstream='{ENC_B}'*/",
        f"SELECT 1 /*traceparent='t',auditstream='{ENC_B}'*/;\n",
        f"SELECT 1 /*route='a\\'b',auditstream='{ENC_B}'*/",
        f"SELECT 1\n/*auditstream='{ENC_B}'*/",
    ],
)
def test_tag_sql_keeps_an_existing_tag(sql: str) -> None:
    assert tag_sql(sql, A) == sql


@pytest.mark.parametrize(
    "sql",
    [
        # A tag that readers do not extract, or that is not the statement's last element.
        f"{UPDATE}/*auditstream='{ENC_B}'*/",
        f"SELECT 1 /*auditstream='{ENC_B}'*/ -- note",
        f"SELECT 1 /*auditstream='{ENC_B}'*/ -- note\n",
        f"SELECT 1 /* auditstream='{ENC_B}' */",
        f"SELECT 1 /*route='/a',auditstream='{ENC_B}'*/",
        f"SELECT /*auditstream='{ENC_B}'*/ 1",
        f"SELECT '/*auditstream=''{ENC_B}''*/'",
        f"SELECT $$ /*auditstream='{ENC_B}'*/ $$",
        "SELECT 1 /*auditstream='!!!'*/",
        f"SELECT 1 /*auditstream='{ENC_B}',auditstream='{ENC_B}'*/",
        # Inside a final `--` comment the engine's reader still reads B (see `decode_sql`), but
        # the spec says a `--` comment does not suppress tagging: the tag goes after `\n`.
        f"SELECT 1 -- /*auditstream='{ENC_B}'*/",
    ],
)
def test_tag_sql_tags_what_readers_would_not_record_from_the_end(sql: str) -> None:
    out = tag_sql(sql, A)
    assert out.startswith(sql)
    assert out != sql
    assert records(out, A)
