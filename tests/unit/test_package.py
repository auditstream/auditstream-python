import re
import tomllib
from pathlib import Path

import auditstream


def test_version_is_a_release_string() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+([ab]\d+|rc\d+)?", auditstream.__version__)


def test_default_collection_leaves_out_only_the_smoke_tests() -> None:
    # tests/smoke passes only against the wheel in a clean venv (the gate and CI run it from a
    # copy outside the tree), so a plain `pytest` must not collect it, and must collect every
    # other test directory.
    root = Path(__file__).resolve().parents[2]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    testpaths = config["tool"]["pytest"]["ini_options"]["testpaths"]
    with_tests = {f"tests/{d.name}" for d in (root / "tests").iterdir() if any(d.glob("test_*.py"))}
    assert "tests/smoke" in with_tests
    assert sorted(testpaths) == sorted(with_tests - {"tests/smoke"})
