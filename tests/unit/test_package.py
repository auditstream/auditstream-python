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


def test_sdist_ships_the_library_and_no_tests() -> None:
    # F-059: the sdist shipped tests that cannot run from it (they need the pinned spec, the CI
    # scripts and workflows, and uv with the network to build). It ships the library only; the
    # CI wheel job checks the built archive against the same list. Read without building, so it
    # needs neither uv nor the network.
    root = Path(__file__).resolve().parents[2]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    sdist = config["tool"]["hatch"]["build"]["targets"]["sdist"]
    assert sdist["include"] == ["/src/auditstream", "/README.md", "/LICENSE"]
    assert "only-include" not in sdist
    assert "force-include" not in sdist
