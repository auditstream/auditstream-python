"""The psycopg2 integration without a database: cursor classes, `instrument`'s checks, and the
import error when psycopg2 is missing (DESIGN 1.1 and 3.3)."""

from __future__ import annotations

import subprocess
import sys
from typing import Any

import pytest
from psycopg2 import extensions, extras

from auditstream.psycopg2 import AuditCursor, audited_cursor_class, instrument


class MyCursor(extras.RealDictCursor):
    pass


def test_audited_cursor_classes_are_created_once_per_base() -> None:
    assert audited_cursor_class(extensions.cursor) is AuditCursor
    for base in (extras.DictCursor, extras.NamedTupleCursor, MyCursor):
        audited: Any = audited_cursor_class(base)
        # AuditCursor sits right above psycopg2's own cursor: every class of `base` runs first.
        mixin_at = audited.__mro__.index(AuditCursor)
        assert audited.__mro__[1:mixin_at] == base.__mro__[: base.__mro__.index(extensions.cursor)]
        assert audited.__mro__[mixin_at + 1] is extensions.cursor
        assert audited_cursor_class(base) is audited
        assert audited_cursor_class(audited) is audited


def test_only_cursors_and_connections_are_accepted() -> None:
    with pytest.raises(TypeError, match="not a psycopg2 cursor class"):
        audited_cursor_class(object)  # type: ignore[type-var]
    with pytest.raises(TypeError, match="not a psycopg2 connection"):
        instrument(object())  # type: ignore[type-var]


def test_without_psycopg2_the_import_error_names_both_packages() -> None:
    blocked = (
        "import sys\n"
        "class Block:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] == 'psycopg2':\n"
        "            raise ImportError('no psycopg2')\n"
        "sys.meta_path.insert(0, Block())\n"
        "try:\n"
        "    import auditstream.psycopg2\n"
        "except ImportError as error:\n"
        "    print(error)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", blocked], capture_output=True, text=True, check=True
    ).stdout
    assert "install psycopg2 or psycopg2-binary" in out


def test_psycopg2_older_than_2_9_is_refused_at_import() -> None:
    """The `copy_from` rebuild sends the text of psycopg2 2.9 (the table name quoted)."""
    old = (
        "import psycopg2\n"
        "psycopg2.__version__ = '2.8.6 (dt dec pq3 ext lo64)'\n"
        "try:\n"
        "    import auditstream.psycopg2\n"
        "except ImportError as error:\n"
        "    print(error)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", old], capture_output=True, text=True, check=True
    ).stdout
    assert "needs psycopg2 2.9 or newer, not 2.8.6" in out
