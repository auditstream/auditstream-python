"""Work that inherits a scope it did not open is documented where a user looks (item 308-9,
audit findings F-016, F-018, F-020): the README, docs/sqlalchemy.md "Threads and pools",
docs/flask.md and the `_scope.py` docstrings. `tests/integration/test_concurrency.py` pins what
these docs say."""

from __future__ import annotations

from pathlib import Path

import pytest

import auditstream.psycopg as ap
from auditstream._scope import Audit, ScopeManager

ROOT = Path(__file__).resolve().parents[2]


def read(*parts: str) -> str:
    return (ROOT / Path(*parts)).read_text(encoding="utf-8")


def section(text: str, title: str) -> str:
    parts = text.split(f"\n## {title}\n", 1)
    return parts[1].split("\n## ", 1)[0] if len(parts) == 2 else ""


def flat(text: str | None) -> str:
    return " ".join((text or "").split())


DOCS = {
    "README": flat(section(read("README.md"), "Scopes")),
    "docs/sqlalchemy.md": flat(section(read("docs", "sqlalchemy.md"), "Threads and pools")),
    "docs/flask.md": flat(section(read("docs", "flask.md"), "How long the scope lasts")),
    "ScopeManager": flat(ScopeManager.__doc__),
}


@pytest.mark.parametrize("name", DOCS)
def test_no_doc_says_that_deferred_work_runs_outside_any_scope(name: str) -> None:
    """Deferred work runs under the scope current where it runs, which may be another
    request's, not under none (F-016, F-018)."""
    text = DOCS[name]
    for wrong in ("runs outside the scope", "do not cross into new threads", "does not inherit"):
        assert wrong not in text


@pytest.mark.parametrize("name", DOCS)
def test_f016_executor_work_needs_bind_with_thread_inherit_context(name: str) -> None:
    text = DOCS[name]
    assert "thread_inherit_context" in text
    assert "free-threaded" in text
    assert "audit.bind(fn)" in text or "`audit.bind`" in text


@pytest.mark.parametrize("name", DOCS)
def test_f018_generator_cleanup_runs_where_the_generator_is_closed(name: str) -> None:
    text = DOCS[name]
    assert "closed or collected" in text
    assert "contextlib.closing" in text


@pytest.mark.parametrize("name", [*DOCS, "auditstream.psycopg"])
def test_f020_a_pool_is_opened_at_startup_outside_any_scope(name: str) -> None:
    text = flat(ap.__doc__) if name == "auditstream.psycopg" else DOCS[name]
    assert "at startup, outside any scope" in text


def test_bind_says_it_wins_over_an_inherited_scope() -> None:
    text = flat(Audit.bind.__doc__)
    assert "thread_inherit_context" in text
    assert "Required for executor work" in text
