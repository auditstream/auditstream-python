"""Audit proof F-041: async views under the gevent worker hang or fail in asgiref, with or without
the extension, and docs/flask.md listed gevent and async views as supported with no caveat.

These docs tests failed on the base (item 308-24). `tests/integration/test_flask_concurrency.py`
runs async views under real gunicorn `sync` and `gthread` workers, where they are supported."""

from __future__ import annotations

from pathlib import Path

import pytest

import auditstream.flask as flask_module

DOCS = (Path(__file__).resolve().parents[2] / "docs" / "flask.md").read_text(encoding="utf-8")


def section(title: str) -> str:
    parts = DOCS.split(f"\n## {title}\n", 1)
    assert len(parts) == 2, f"docs/flask.md has no {title!r} section"
    return " ".join(parts[1].split("\n## ", 1)[0].split())


@pytest.mark.parametrize("title", ["Async views", "Workers"])
def test_docs_say_async_views_are_not_supported_under_gevent(title: str) -> None:
    assert "Async views are not supported under the gevent worker" in section(title)


def test_docs_name_the_workers_async_views_are_supported_on() -> None:
    assert "the gunicorn `sync` and `gthread` workers" in section("Async views")


def test_module_docstring_says_async_views_are_not_supported_under_gevent() -> None:
    doc = " ".join((flask_module.__doc__ or "").split())
    assert "not supported under gunicorn's gevent worker" in doc
