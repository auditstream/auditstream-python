"""scripts/ci/check_sdist.py: the CI check that the published sdist ships the library only."""

from __future__ import annotations

import importlib.util
import io
import tarfile
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "check_sdist.py"
LIBRARY = ["src/auditstream/__init__.py", "src/auditstream/py.typed", "README.md", "LICENSE"]
LIBRARY += ["pyproject.toml", "PKG-INFO", ".gitignore"]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_sdist", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sdist(tmp_path: Path, files: list[str]) -> str:
    path = tmp_path / "auditstream-1.0.0.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        for name in files:
            info = tarfile.TarInfo(f"auditstream-1.0.0/{name}")
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
    return str(path)


def test_the_library_alone_passes(tmp_path: Path) -> None:
    assert _load().main(["check_sdist.py", _sdist(tmp_path, LIBRARY)]) == 0


@pytest.mark.parametrize(
    "extra",
    [
        # What the sdist shipped before F-059 was fixed, and what it shipped on the way.
        "tests/unit/test_package.py",
        "conformance.json",
        "scripts/ci/check_prepared.py",
        ".github/workflows/ci.yml",
        "docs/flask.md",
        "examples/flask/README.md",
        "src/auditstream/sub/module.py",
    ],
)
def test_anything_else_fails(tmp_path: Path, extra: str) -> None:
    check = _load()
    path = _sdist(tmp_path, [*LIBRARY, extra])
    assert check.unexpected(path) == [extra]
    assert check.main(["check_sdist.py", path]) == 1


def test_an_sdist_without_the_package_fails(tmp_path: Path) -> None:
    path = _sdist(tmp_path, ["README.md", "LICENSE", "pyproject.toml", "PKG-INFO"])
    assert _load().main(["check_sdist.py", path]) == 1
