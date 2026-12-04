"""Fail unless the built wheel and sdist are what release.yml may publish.

    python3 scripts/ci/check_dist.py dist/*

- The sdist ships the library only (F-059): the tests need the repository (the pinned spec, the
  engine CLI, PostgreSQL, the CI scripts and workflows), so it leaves them out (pyproject.toml).
- Both declare a Metadata-Version the pinned publish action accepts (see release.yml).

Standard library only: the CI job that builds the published files runs nothing else.
"""

from __future__ import annotations

import email.parser
import re
import sys
import tarfile
import zipfile

# pypa/gh-action-pypi-publish v1.12.4 (release.yml) bundles twine 6.1 and packaging 24.2, which
# know core metadata up to 2.4; pyproject.toml sets core-metadata-version to match.
METADATA_VERSIONS = {"2.1", "2.2", "2.3", "2.4"}
ALLOWED = re.compile(
    r"src/auditstream/(\w+/)*(\w+\.py|py\.typed)|README\.md|LICENSE|pyproject\.toml|PKG-INFO|\.gitignore"
)


def _metadata_version(text: bytes) -> str:
    return email.parser.BytesParser().parsebytes(text, headersonly=True)["Metadata-Version"] or ""


def problems(path: str) -> list[str]:
    if path.endswith(".whl"):
        with zipfile.ZipFile(path) as wheel:
            (name,) = [n for n in wheel.namelist() if n.endswith(".dist-info/METADATA")]
            version = _metadata_version(wheel.read(name))
        found: list[str] = []
    else:
        with tarfile.open(path) as archive:
            members = archive.getmembers()
            found = [f"not a regular file: {m.name}" for m in members if not m.isfile()]
            names = [m.name.partition("/")[2] or f"/{m.name}" for m in members if m.isfile()]
            pkg_info = next(
                (m for m in members if m.name.count("/") == 1 and m.name.endswith("/PKG-INFO")),
                None,
            )
            stream = archive.extractfile(pkg_info) if pkg_info else None
            version = _metadata_version(stream.read()) if stream else ""
        found += [f"not the library: {n}" for n in sorted(names) if not ALLOWED.fullmatch(n)]
        if "src/auditstream/__init__.py" not in names:
            found.append("missing: src/auditstream/__init__.py")
    if version not in METADATA_VERSIONS:
        found.append(f"Metadata-Version {version!r}, not one of {sorted(METADATA_VERSIONS)}")
    return found


def main(argv: list[str]) -> int:
    failed = False
    for path in argv[1:]:
        for problem in problems(path):
            print(f"{path}: {problem}", file=sys.stderr)
            failed = True
    return 1 if failed or len(argv) < 2 else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
