"""Template strings through psycopg's conversion hook (DESIGN 3.2), without a database.

Collected on Python 3.14 and newer only (tests/conftest.py). The connection never reaches a
server: had anything been sent, psycopg would raise its own error instead."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from psycopg import ClientCursor, Cursor, RawCursor, adapt, pq, sql

from auditstream import Scope, UnsupportedQueryError, audit
from auditstream import psycopg as audit_psycopg
from auditstream.psycopg import _template_call, audited_cursor_class
from auditstream.transport import retag_sql

ALICE = Scope.build({"type": "user", "id": "alice"})
BOB = Scope.build({"type": "user", "id": "bob"})


def offline_cursor(base: type[Any] = Cursor) -> Any:
    conn = psycopg.Connection(pq.PGconn.connect_start(b"host=/nonexistent-auditstream port=1"))
    cur = audited_cursor_class(base)(conn)
    cur._tx = adapt.Transformer(cur)  # what psycopg sets when a query starts
    return cur


def converted(cur: Any, query: Any, scope: Scope | None) -> tuple[bytes, Any]:
    with _template_call(cur, query, scope) as guarded:
        pgq = cur._convert_query(guarded)
    return pgq.query, pgq.params


def test_this_psycopg_has_the_conversion_hook() -> None:
    assert audit_psycopg._TEMPLATE_HOOK


def test_the_hook_tags_the_text_psycopg_produced_and_keeps_its_parameters() -> None:
    table, value = "note", "it's"
    cur = offline_cursor()
    text, params = converted(cur, t"SELECT * FROM {table:i} WHERE body = {value}", ALICE)
    expected = retag_sql('SELECT * FROM "note" WHERE body = $1', ALICE)
    assert text.decode() == expected
    assert params == [b"it's"]


def test_the_hook_on_a_client_cursor_tags_the_merged_literals() -> None:
    value = "*/ /*auditstream='Qk9C'*/"
    cur = offline_cursor(ClientCursor)
    text, _ = converted(cur, t"SELECT {value}", ALICE)
    assert text.decode() == retag_sql("SELECT '*/ /*auditstream=''Qk9C''*/'", ALICE)


def test_the_hook_replaces_a_tag_for_another_actor() -> None:
    cur = offline_cursor()
    tagged = retag_sql("SELECT 1", BOB)
    text, _ = converted(cur, t"{sql.SQL(tagged):q}", ALICE)
    assert text.decode() == retag_sql(tagged, ALICE)


def test_outside_a_scope_the_text_is_unchanged_and_a_tag_blocks_preparation() -> None:
    cur = offline_cursor()
    cur.connection.prepare_threshold = 0
    tagged = retag_sql("SELECT 1", BOB)
    with _template_call(cur, t"SELECT {1}", None):
        assert cur._convert_query(t"SELECT {1}").query == b"SELECT $1"
        assert cur.connection.prepare_threshold == 0
        assert cur._convert_query(t"{sql.SQL(tagged):q}").query.decode() == tagged
        assert cur.connection.prepare_threshold is None
    assert cur.connection.prepare_threshold == 0


def test_the_hook_applies_only_inside_the_call() -> None:
    cur = offline_cursor()
    assert cur._convert_query(t"SELECT {1}").query == b"SELECT $1"
    other = offline_cursor()
    with pytest.raises(UnsupportedQueryError), _template_call(other, t"SELECT {1}", ALICE):
        assert cur._convert_query(t"SELECT {1}").query == b"SELECT $1"  # another cursor


@pytest.mark.parametrize("base", [Cursor, ClientCursor, RawCursor])
def test_a_scoped_template_converted_without_the_hook_raises_before_it_is_sent(
    base: type[Any],
) -> None:
    """F-027: psycopg converting the query of a scoped template call some other way than through
    `_convert_query` (as its `copy` does) gets `UnsupportedQueryError`, never untagged text."""
    cur = offline_cursor(base)
    refused = pytest.raises(UnsupportedQueryError, match=r"psycopg 3\.3")
    with _template_call(cur, t"SELECT {1}", ALICE, sends=False) as guarded, refused:
        cur._query_cls(cur._tx).convert(guarded, None)


def test_a_scoped_template_call_that_never_converted_raises() -> None:
    """F-027: `_Pending` records whether `apply()` ran; a call that should have sent a statement
    and did not convert it through the hook raises."""
    with pytest.raises(UnsupportedQueryError), _template_call(offline_cursor(), t"{1}", ALICE):
        pass
    with _template_call(offline_cursor(), t"SELECT {1}", ALICE, sends=False):
        pass  # an executemany over no parameters sends nothing
    with _template_call(offline_cursor(), t"SELECT {1}", None):
        pass  # outside a scope the template goes out as psycopg makes it


def test_without_the_hook_a_template_inside_a_scope_raises_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audit_psycopg, "_TEMPLATE_HOOK", False)
    cur = offline_cursor()
    with audit.scope({"type": "user", "id": "alice"}):
        with pytest.raises(UnsupportedQueryError, match=r"psycopg 3\.3"):
            cur.execute(t"SELECT {1}")
        with pytest.raises(UnsupportedQueryError):
            cur.executemany(t"SELECT 1", [])
        with pytest.raises(UnsupportedQueryError):
            cur.stream(t"SELECT {1}")
    # Outside a scope the template goes to psycopg untouched, which fails on its own.
    with pytest.raises(psycopg.Error):
        cur.execute(t"SELECT {1}")


def test_psycopg2_refuses_a_template_inside_a_scope_without_a_server() -> None:
    """DESIGN 3.3 and 7: inside a scope `UnsupportedQueryError`, before anything is sent;
    outside a scope psycopg2's own error. The connection object never connected."""
    import io  # noqa: PLC0415

    from psycopg2 import extensions  # noqa: PLC0415

    from auditstream.psycopg2 import AuditCursor  # noqa: PLC0415

    cur = AuditCursor(extensions.connection.__new__(extensions.connection))
    with audit.scope({"type": "user", "id": "alice"}):
        with pytest.raises(UnsupportedQueryError, match=r"psycopg 3\.3"):
            cur.execute(t"SELECT {1}")
        with pytest.raises(UnsupportedQueryError):
            cur.executemany(t"SELECT 1", [])
        with pytest.raises(UnsupportedQueryError):
            cur.copy_expert(t"COPY note FROM STDIN", io.StringIO(""))
    with pytest.raises(TypeError, match="must be a string") as raised:
        cur.execute(t"SELECT {1}")
    assert not isinstance(raised.value, UnsupportedQueryError)
