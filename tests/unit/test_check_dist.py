"""scripts/ci/check_dist.py: the CI check of the wheel and sdist that release.yml publishes."""

from __future__ import annotations

import importlib.util
import io
import tarfile
import tomllib
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "check_dist.py"
LIBRARY = ["src/auditstream/__init__.py", "src/auditstream/py.typed", "README.md", "LICENSE"]
LIBRARY += ["pyproject.toml", ".gitignore"]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_dist", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sdist(tmp_path: Path, files: list[str], metadata: str = "2.4") -> str:
    path = tmp_path / "auditstream-1.0.0.tar.gz"
    contents = {name: b"x" for name in files}
    contents["PKG-INFO"] = f"Metadata-Version: {metadata}\nName: auditstream\n".encode()
    with tarfile.open(path, "w:gz") as archive:
        for name, data in contents.items():
            info = tarfile.TarInfo(f"auditstream-1.0.0/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return str(path)


def _wheel(tmp_path: Path, metadata: str) -> str:
    path = tmp_path / "auditstream-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as wheel:
        wheel.writestr("auditstream/__init__.py", "")
        wheel.writestr("auditstream-1.0.0.dist-info/METADATA", f"Metadata-Version: {metadata}\n")
    return str(path)


def test_the_library_alone_passes(tmp_path: Path) -> None:
    files = [*LIBRARY, "src/auditstream/sub/module.py"]
    paths = [_sdist(tmp_path, files), _wheel(tmp_path, "2.4")]
    assert _load().main(["check_dist.py", *paths]) == 0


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
        "src/auditstream/data.json",
    ],
)
def test_anything_else_fails(tmp_path: Path, extra: str) -> None:
    check = _load()
    path = _sdist(tmp_path, [*LIBRARY, extra])
    assert check.problems(path) == [f"not the library: {extra}"]
    assert check.main(["check_dist.py", path]) == 1


def test_an_sdist_without_the_package_or_with_a_link_fails(tmp_path: Path) -> None:
    check = _load()
    assert check.problems(_sdist(tmp_path, ["README.md", "LICENSE"])) == [
        "missing: src/auditstream/__init__.py"
    ]
    path = tmp_path / "linked.tar.gz"
    with tarfile.open(_sdist(tmp_path, LIBRARY)) as src, tarfile.open(path, "w:gz") as out:
        for member in src.getmembers():
            out.addfile(member, src.extractfile(member))
        link = tarfile.TarInfo("auditstream-1.0.0/src/auditstream/link.py")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        out.addfile(link)
    assert check.problems(str(path)) == [
        "not a regular file: auditstream-1.0.0/src/auditstream/link.py"
    ]


def test_a_metadata_version_the_publish_action_rejects_fails(tmp_path: Path) -> None:
    # hatchling 1.33 writes Metadata-Version 2.5 unless pyproject.toml says otherwise; the twine
    # of pypa/gh-action-pypi-publish v1.12.4 (release.yml) knows versions up to 2.4.
    check = _load()
    assert check.main(["check_dist.py", _wheel(tmp_path, "2.5")]) == 1
    assert check.main(["check_dist.py", _sdist(tmp_path, LIBRARY, metadata="2.5")]) == 1


def test_both_targets_write_metadata_the_publish_action_accepts() -> None:
    targets = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]
    for target in ("wheel", "sdist"):
        version = targets["build"]["targets"][target]["core-metadata-version"]
        assert version in _load().METADATA_VERSIONS, target
