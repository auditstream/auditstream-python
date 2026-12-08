"""Proof for audit finding F-027: when psycopg stops routing a template through
`Cursor._convert_query` but keeps that method with its signature, a template inside a scope must
raise `UnsupportedQueryError` and send nothing (DESIGN 3.2 and 9.16: "never an untagged
statement").

The refactor is simulated on psycopg 3.3's own generators: their source, with the one call to
`self._convert_query(query, params)` replaced by the inline conversion that the method does
(`self._query_cls(self._tx)` then `.convert(query, params)`), as psycopg already does for `copy`.
Collected on Python 3.14 and newer only (tests/conftest.py).
"""

from __future__ import annotations

import inspect
import textwrap
import uuid
from typing import Any

import pytest
from psycopg import _cursor_base

import auditstream.psycopg as ap
from auditstream import audit
from auditstream.errors import UnsupportedQueryError
from auditstream.psycopg import AuditConnection
from tests.support import db
from tests.support.db import Database

ALICE = {"type": "user", "id": "alice"}
CALL = "self._convert_query(query, params)"
GENERATORS = ("_execute_gen", "_executemany_gen_pipeline", "_executemany_gen_no_pipeline")


def _inline_convert(cur: Any, query: Any, params: Any) -> Any:
    pgq = cur._query_cls(cur._tx)
    pgq.convert(query, params)
    return pgq


def _without_hook(name: str) -> Any:
    source = textwrap.dedent(inspect.getsource(getattr(_cursor_base.BaseCursor, name)))
    assert source.count(CALL) == 1, name
    source = source.replace(CALL, "_inline_convert(self, query, params)")
    namespace = dict(vars(_cursor_base), _inline_convert=_inline_convert)
    exec(compile(source, _cursor_base.__file__, "exec"), namespace)
    return namespace[name]


@pytest.fixture
def refactored_psycopg(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in GENERATORS:
        monkeypatch.setattr(_cursor_base.BaseCursor, name, _without_hook(name))
    # The import-time check still accepts this psycopg: same version, same private signature.
    assert ap._hook_available() is True
    assert ap._TEMPLATE_HOOK is True


@pytest.mark.parametrize("call", ["execute", "executemany"])
def test_f027_template_in_scope_raises_when_the_hook_is_bypassed(
    database: Database, refactored_psycopg: None, call: str
) -> None:
    run = str(uuid.uuid4())
    raised = False
    with AuditConnection.connect(database.dsn) as conn:
        with audit.scope(ALICE):
            try:
                if call == "execute":
                    conn.execute(t"INSERT INTO note (run, writer, body) VALUES ({run}, 'a', 'x')")
                else:
                    conn.cursor().executemany(
                        t"INSERT INTO note (run, writer, body) VALUES ({run}, 'a', 'x')", [None]
                    )
            except UnsupportedQueryError:
                raised = True
        sent = db.sent_queries(conn)
        actors = [a for a, _, _ in db.changes(conn)]
        conn.rollback()
    assert (raised, sent, actors) == (True, [], []), (
        f"raised={raised}; sent {sent!r}; recorded actors {actors!r}"
    )
