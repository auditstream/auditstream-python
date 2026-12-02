"""The conformance fixtures of the pinned specification, checked against `conformance.json`.

The fixtures come from `AUDITSTREAM_SPEC_DIR`, which is either the `spec/` directory of the
release (holding `conformance/`) or its `conformance/` directory itself. Before any case is
read, every file that `conformance.json` pins is checked against its SHA-256. An unset variable,
a missing file, a hash mismatch or a file without cases is an error, so the run fails; nothing
is skipped.
"""

from __future__ import annotations

import functools
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.support import env

REPOSITORY = Path(__file__).resolve().parents[2]
MANIFEST = REPOSITORY / "conformance.json"


class FixtureError(RuntimeError):
    """The fixtures are missing, do not match their pinned hashes, or have no cases."""


@dataclass(frozen=True)
class Case:
    """One case of a fixture file; `id` is `<file-stem>/<case-name>`."""

    id: str
    name: str
    description: str
    input: Any
    expected: Any


def read_manifest(path: Path = MANIFEST) -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if not manifest.get("files"):
        raise FixtureError(f"{path} pins no fixture file")
    return manifest


def conformance_root(base: Path) -> Path:
    """The directory holding `transport/`: `<base>/conformance` or `<base>` itself."""
    for candidate in (base / "conformance", base):
        if (candidate / "transport").is_dir():
            return candidate
    raise FixtureError(f"{base} holds neither conformance/transport nor transport")


def verify(root: Path, files: Mapping[str, str]) -> None:
    """Check every pinned file of `root` against its SHA-256, and that no other file is there."""
    problems = [
        f"{path.relative_to(root).as_posix()}: not pinned"
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.relative_to(root).as_posix() not in files
    ]
    for relative, expected in sorted(files.items()):
        path = root / relative
        if not path.is_file():
            problems.append(f"{relative}: missing")
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            problems.append(f"{relative}: sha256 {actual}, pinned {expected}")
    if problems:
        details = "; ".join(problems)
        raise FixtureError(f"fixtures in {root} do not match conformance.json: {details}")


@functools.cache
def pinned_root() -> Path:
    """The verified conformance directory of `AUDITSTREAM_SPEC_DIR` (checked once per run)."""
    root = conformance_root(env.spec_dir())
    verify(root, read_manifest()["files"])
    return root


def load_cases(
    relative: str, root: Path | None = None, spec_version: str | None = None
) -> list[Case]:
    """The cases of one fixture file, such as `transport/encode.json`."""
    if root is None:
        root = pinned_root()
    if spec_version is None:
        spec_version = read_manifest()["specVersion"]
    document = json.loads((root / relative).read_text(encoding="utf-8"))
    if document.get("spec") != spec_version:
        raise FixtureError(f"{relative} is for spec {document.get('spec')!r}, not {spec_version}")
    stem = Path(relative).stem
    cases = [
        Case(
            id=f"{stem}/{raw['name']}",
            name=raw["name"],
            description=raw.get("description", ""),
            input=raw["input"],
            expected=raw["expected"],
        )
        for raw in document.get("cases", [])
    ]
    if not cases:
        raise FixtureError(f"{relative} has no cases")
    names = [case.name for case in cases]
    if len(set(names)) != len(names):
        raise FixtureError(f"{relative} has duplicate case names")
    return cases


def case_params(relative: str) -> list[Any]:
    """`pytest.param` per case, with the id `<file-stem>/<case-name>` the gate looks for."""
    return [pytest.param(case, id=case.id) for case in load_cases(relative)]
