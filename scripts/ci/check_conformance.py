"""Fail when one job's JUnit output does not show every transport conformance case passed.

pytest's exit status says nothing of a case that was not collected (a collection condition on
the pooler or the PostgreSQL major, a `-k`, a dropped runner). This check reads the fixtures of
the pinned specification and requires, in the JUnit file of one job:

- `test_transport_conformance.py::test_case[<stem>/<case>]` passed, for every case of every
  `transport/*.json` fixture (the psycopg 3 and reader runners);
- `test_transport_conformance.py::test_active_scope_on_psycopg2[active-scope/<case>]` passed,
  for every case of `transport/active-scope.json` (the psycopg2 runner).

A result is matched exactly by (test module, test function, case id): another runner's result
for the same case, or the same case in another job, does not count. A result is passed when no
entry with its name holds a failure, an error or a skip.

    python scripts/ci/check_conformance.py <spec-dir> <junit.xml>

`<spec-dir>` is `AUDITSTREAM_SPEC_DIR`: the release's `spec/` directory or its `conformance/`.
"""

import json
import re
import sys
from pathlib import Path
from xml.etree import ElementTree

MODULE = "tests.conformance.test_transport_conformance"
PSYCOPG2 = "test_active_scope_on_psycopg2"
TEST_ID = re.compile(r"(\w+)\[(.*)\]", re.DOTALL)


def case_ids(spec_dir: Path) -> list[str]:
    """Every `<stem>/<case>` of the transport fixtures, or an empty list when there is none."""
    for transport in (spec_dir / "conformance" / "transport", spec_dir / "transport"):
        if transport.is_dir():
            return [
                f"{fixture.stem}/{case['name']}"
                for fixture in sorted(transport.glob("*.json"))
                for case in json.loads(fixture.read_text(encoding="utf-8"))["cases"]
            ]
    return []


def required(ids: list[str]) -> list[tuple[str, str]]:
    psycopg2 = [(PSYCOPG2, case) for case in ids if case.startswith("active-scope/")]
    return [("test_case", case) for case in ids] + psycopg2


def results(junit: Path) -> dict[tuple[str, str], bool]:
    """(function, case id) -> passed, for the test cases of the conformance module."""
    found: dict[tuple[str, str], bool] = {}
    for testcase in ElementTree.parse(junit).getroot().iter("testcase"):
        match = TEST_ID.fullmatch(testcase.get("name", ""))
        if testcase.get("classname") != MODULE or match is None:
            continue
        key = (match.group(1), match.group(2))
        passed = not any(child.tag in ("failure", "error", "skipped") for child in testcase)
        # pytest writes a teardown error as a second entry with the same name.
        found[key] = found.get(key, True) and passed
    return found


def main(args: list[str]) -> int:
    if len(args) != 2:
        print("usage: check_conformance.py <spec-dir> <junit.xml>")
        return 1
    ids = case_ids(Path(args[0]))
    if not ids or not any(case.startswith("active-scope/") for case in ids):
        print(f"no transport conformance case (or no active-scope case) in {args[0]}")
        return 1
    found = results(Path(args[1]))
    expected = required(ids)
    missing = [key for key in expected if not found.get(key, False)]
    print(f"{len(expected) - len(missing)} of {len(expected)} conformance results passed")
    for function, case in missing[:20]:
        state = "not passed" if (function, case) in found else "not run"
        print(f"{state}: {MODULE}::{function}[{case}]")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
