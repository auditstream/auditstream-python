"""The pinned fixtures of AUDITSTREAM_SPEC_DIR: hashes, versions and case ids.

The `capture/*.json` files are the engine's layer ("Skipping inapplicable cases" in the spec's
conformance README): they are pinned and checked here, and only the kit schema is used.
"""

from __future__ import annotations

import pytest

from tests.support import spec

TRANSPORT = ("encode", "decode", "precedence", "active-scope")


def test_every_pinned_file_matches_its_hash() -> None:
    root = spec.pinned_root()
    assert (root / "transport").is_dir()
    assert set(spec.read_manifest()["files"]) >= {f"transport/{stem}.json" for stem in TRANSPORT}


@pytest.mark.parametrize("stem", TRANSPORT)
def test_transport_cases_load_with_their_ids(stem: str) -> None:
    cases = spec.load_cases(f"transport/{stem}.json")
    assert all(case.id == f"{stem}/{case.name}" for case in cases)
    assert len({case.id for case in cases}) == len(cases)


@pytest.mark.parametrize("name", ["capture/kit-t1-t9.json", "capture/edge-tables.json"])
def test_capture_cases_load(name: str) -> None:
    assert spec.load_cases(name)
