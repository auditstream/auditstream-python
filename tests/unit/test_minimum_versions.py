"""F-031, F-043: the lowest versions the extras declare are the ones a CI job runs the suite on.

`scripts/ci/minimum-versions.txt` pins each extra at its floor, and the minimum-versions job of
`ci.yml` installs it over the lock file. These tests keep the pins, the floors and the job
together, and keep the psycopg floor at 3.3: 3.2 has neither the template conversion step nor
`Cursor.results()`, and the suite does not pass there."""

from __future__ import annotations

from importlib.metadata import requires
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[2]
PINS = ROOT / "scripts" / "ci" / "minimum-versions.txt"
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _floor(extra: str) -> Version:
    for line in requires("auditstream-sdk") or []:
        req = Requirement(line)
        if req.name == extra and req.marker is not None and req.marker.evaluate({"extra": extra}):
            floors = [Version(s.version) for s in req.specifier if s.operator == ">="]
            assert len(floors) == 1, f"{extra} extra is {req.specifier}: no single >= floor"
            return floors[0]
    raise AssertionError(f"no {extra} requirement in the installed metadata")


def _pins() -> dict[str, Version]:
    pins: dict[str, Version] = {}
    for raw in PINS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        req = Requirement(line)
        (spec,) = req.specifier
        assert spec.operator == "==", f"{line}: not an exact pin"
        pins[req.name] = Version(spec.version)
    return pins


@pytest.mark.parametrize("extra", ["psycopg", "sqlalchemy", "flask"])
def test_the_minimum_job_pins_each_extra_at_its_floor(extra: str) -> None:
    floor = _floor(extra)
    assert _pins().get(extra) == floor, f"{PINS.name} does not pin {extra}=={floor}"


def test_the_psycopg_floor_has_the_3_3_statement_paths() -> None:
    assert _floor("psycopg") >= Version("3.3"), "psycopg 3.2 is not tested and fails the suite"
    pins = _pins()
    assert pins.get("psycopg-binary") == pins.get("psycopg"), "the binary must match psycopg"


def test_werkzeug_is_on_the_flask_floor_line() -> None:
    werkzeug = _pins().get("werkzeug")
    assert werkzeug is not None, f"{PINS.name} does not pin werkzeug"
    assert werkzeug.release[:2] == _floor("flask").release[:2]


def test_ci_runs_the_suite_on_the_pins() -> None:
    text = CI.read_text(encoding="utf-8")
    assert "-r scripts/ci/minimum-versions.txt" in text, "no CI job installs the minimum pins"
