"""F-057: the template hook check must not accept a psycopg version it was never tested with:
3.3 is the only tested minor (3.2 has no template support). Collected on Python 3.14 and newer
only (tests/conftest.py), like the other hook tests."""

from __future__ import annotations

import psycopg
import pytest

from auditstream import psycopg as audit_psycopg


@pytest.mark.parametrize("version", ["3.2.13", "3.4.0", "4.0.0", "4.1.2", "5.0.0"])
def test_the_hook_check_rejects_an_untested_psycopg_major(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    # The signature of Cursor._convert_query is unchanged here, as it could be in a psycopg 4
    # whose conversion step means something else: only the version can tell them apart.
    monkeypatch.setattr(psycopg, "__version__", version)
    assert audit_psycopg._hook_available() is False


def test_the_hook_check_accepts_the_tested_minor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(psycopg, "__version__", "3.3.0")
    assert audit_psycopg._hook_available() is True
