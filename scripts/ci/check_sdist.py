"""Fail unless the sdist ships the library only (F-059).

    python3 scripts/ci/check_sdist.py dist/auditstream-<version>.tar.gz

The tests need the repository (the pinned spec, the engine CLI, PostgreSQL, the CI scripts and
workflows), so the sdist leaves them out (pyproject.toml). Standard library only: the CI job that
builds the published files runs nothing else.
"""

from __future__ import annotations

import re
import sys
import tarfile

ALLOWED = re.compile(
    r"src/auditstream/[^/]+|README\.md|LICENSE|pyproject\.toml|PKG-INFO|\.gitignore"
)


def unexpected(path: str) -> list[str]:
    with tarfile.open(path) as archive:
        names = [m.name.split("/", 1)[1] for m in archive.getmembers() if m.isfile()]
    if "src/auditstream/__init__.py" not in names:
        return ["(missing) src/auditstream/__init__.py"]
    return sorted(n for n in names if not ALLOWED.fullmatch(n))


def main(argv: list[str]) -> int:
    extra = unexpected(argv[1])
    for name in extra:
        print(f"{argv[1]}: not the library: {name}", file=sys.stderr)
    return 1 if extra else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
