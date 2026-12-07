"""scripts/ci/check_prepared.py: the CI scan for tagged statements prepared on the server."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "check_prepared.py"
TAG = "auditstream" + "='eyJ0eXBlIjoidXNlciIsImlkIjoidSJ9'"
UNNAMED = f"@@t [1] LOG:  execute <unnamed>: UPDATE t SET a = 1 /*{TAG}*/\n"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_prepared", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def scan(tmp_path: Path, *logs: str) -> int:
    paths = []
    for index, text in enumerate(logs):
        path = tmp_path / f"postgresql-{index}.log"
        path.write_text(text, encoding="utf-8")
        paths.append(str(path))
    result: int = load().main(paths)
    return result


@pytest.mark.parametrize(
    "line",
    [
        f"@@t [1] LOG:  execute _pg3_0: UPDATE t SET a = 1 /*{TAG}*/",
        f"@@t [1] LOG:  duration: 0.1 ms  execute s1/p1: UPDATE t /*{TAG}*/",
        f"@@t [1] LOG:  statement: PREPARE p AS SELECT 1 /*{TAG}*/",
        f"@@t [1] LOG:  statement: /* c */ PREPARE p AS SELECT 1 /*{TAG}*/",
        f"@@t [1] LOG:  statement: SELECT 0; PREPARE p AS SELECT 1 /*{TAG}*/",
        f"@@t [1] LOG:  statement: SELECT 0;\n\tprepare p (int) AS SELECT $1 /*{TAG}*/",
    ],
)
def test_a_prepared_tagged_statement_fails(tmp_path: Path, line: str) -> None:
    assert scan(tmp_path, UNNAMED + line + "\n") == 1


# Extended protocol: psycopg 3 sends SQL text as an unnamed extended-protocol execution, so a
# SQL-level PREPARE it sends is logged as `execute <unnamed>:`, never as `statement:`. The samples
# are those of the local gate's self-test.
@pytest.mark.parametrize(
    "entry",
    [
        "@@2026-12-04 10:00:01.000 UTC [1] LOG:  execute <unnamed>: "
        "PREPARE p AS SELECT 1 /*auditstream='x'*/\n",
        "@@2026-12-04 10:00:01.000 UTC [1] LOG:  duration: 0.120 ms  execute <unnamed>: "
        "/* leading */ prepare p as select 1\n  /*auditstream='x'*/\n",
        # A PREPARE after `;` in the same unnamed execution, as for `statement:` above.
        f"@@t [1] LOG:  execute <unnamed>: SELECT 0; PREPARE p AS SELECT 1 /*{TAG}*/\n",
    ],
)
def test_a_tagged_prepare_in_an_unnamed_execution_fails(tmp_path: Path, entry: str) -> None:
    assert scan(tmp_path, UNNAMED + entry) == 1


def test_an_untagged_prepare_in_an_unnamed_execution_passes(tmp_path: Path) -> None:
    entry = "@@2026-12-04 10:00:01.000 UTC [1] LOG:  execute <unnamed>: PREPARE q AS SELECT 1\n"
    assert scan(tmp_path, UNNAMED + entry) == 0


def test_unprepared_tagged_statements_pass(tmp_path: Path) -> None:
    other = "@@t [1] LOG:  execute _pg3_0: SELECT 1\n"
    simple = f"@@t [1] LOG:  statement: UPDATE t SET a = 1 /*{TAG}*/\n"
    assert scan(tmp_path, UNNAMED + other + simple) == 0


def test_no_log_fails(tmp_path: Path) -> None:
    assert scan(tmp_path) == 1


def test_a_log_without_statements_fails(tmp_path: Path) -> None:
    # log_statement was not applied: nothing would ever be found.
    assert scan(tmp_path, "@@t [1] LOG:  database system is ready\n") == 1
