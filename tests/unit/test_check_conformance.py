"""scripts/ci/check_conformance.py: per-job transport conformance coverage (F-050).

The unit job has no pinned specification, so the fixtures here are synthetic, shaped like the
pinned ones: four transport files, seven active-scope cases. The two failing samples are those
of F-050's proof: a PgBouncer job that collected no decode or precedence case, and a job where
only the psycopg2 runner ran the active-scope cases.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from xml.sax.saxutils import quoteattr

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "check_conformance.py"
MODULE = "tests.conformance.test_transport_conformance"
COUNTS = {"encode": 3, "decode": 3, "precedence": 2, "active-scope": 7}
IDS = [f"{stem}/case-{n}" for stem, count in COUNTS.items() for n in range(count)]
ALL = [(MODULE, f"test_case[{i}]") for i in IDS] + [
    (MODULE, f"test_active_scope_on_psycopg2[{i}]") for i in IDS if i.startswith("active-scope/")
]


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_conformance", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def spec_dir(tmp_path: Path) -> Path:
    transport = tmp_path / "spec" / "conformance" / "transport"
    transport.mkdir(parents=True)
    for stem, count in COUNTS.items():
        cases = [{"name": f"case-{n}"} for n in range(count)]
        (transport / f"{stem}.json").write_text(json.dumps({"cases": cases}), encoding="utf-8")
    return tmp_path / "spec"


def check(spec_dir: Path, rows: list[tuple[str, str]], body: str = "") -> int:
    junit = spec_dir.parent / "junit.xml"
    cases = "".join(
        f"<testcase classname={quoteattr(c)} name={quoteattr(n)} time='0.01'>"
        f"{body if n == rows[0][1] else ''}</testcase>"
        for c, n in rows
    )
    junit.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>", encoding="utf-8")
    result: int = load().main([str(spec_dir), str(junit)])
    return result


def test_every_case_passed_passes(spec_dir: Path) -> None:
    assert check(spec_dir, ALL) == 0
    assert check(spec_dir / "conformance", ALL) == 0  # AUDITSTREAM_SPEC_DIR may name either


def test_pgbouncer_job_without_reader_cases_fails(spec_dir: Path) -> None:
    """F-050 proof, legA: the PgBouncer job collected no decode or precedence case."""
    rows = [row for row in ALL if "[decode/" not in row[1] and "[precedence/" not in row[1]]
    assert check(spec_dir, rows) == 1


def test_psycopg2_twin_does_not_cover_the_psycopg3_runner(spec_dir: Path) -> None:
    """F-050 proof, legB: test_case[active-scope/*] absent, only the psycopg2 runner ran them."""
    rows = [row for row in ALL if not row[1].startswith("test_case[active-scope/")]
    assert check(spec_dir, rows) == 1


def test_the_psycopg2_runner_is_required(spec_dir: Path) -> None:
    rows = [row for row in ALL if not row[1].startswith("test_active_scope_on_psycopg2")]
    assert check(spec_dir, rows) == 1


@pytest.mark.parametrize("body", ["<failure/>", "<error/>", "<skipped/>"])
def test_a_case_not_passed_fails(spec_dir: Path, body: str) -> None:
    assert check(spec_dir, ALL, body) == 1


def test_a_teardown_error_entry_fails(spec_dir: Path) -> None:
    assert check(spec_dir, [*ALL, ALL[0]], "<error/>") == 1


@pytest.mark.parametrize(
    "replace",
    [
        (MODULE, "test_case[x/decode/case-0]"),  # the id only holds the case id
        ("tests.conformance.test_transport_cases", "test_case[decode/case-0]"),
    ],
)
def test_ids_are_matched_exactly(spec_dir: Path, replace: tuple[str, str]) -> None:
    rows = [replace if row == (MODULE, "test_case[decode/case-0]") else row for row in ALL]
    assert check(spec_dir, rows) == 1


def test_a_spec_dir_without_fixtures_fails(tmp_path: Path) -> None:
    assert check(tmp_path, ALL) == 1
