"""The test scaffolding itself: environment, fixture loader and collection rule."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests import conftest
from tests.support import env, spec

TRANSPORT_FILES = ("active-scope", "decode", "encode", "precedence")


def write_fixtures(root: Path, cases: list[dict[str, object]] | None = None) -> dict[str, str]:
    """A small conformance directory under `root`; returns its pinned hashes."""
    if cases is None:
        cases = [{"name": "one", "input": {}, "expected": {}}]
    (root / "transport").mkdir(parents=True)
    document = {"spec": "0.2.1", "kind": "transport_encode", "cases": cases}
    (root / "transport" / "encode.json").write_text(json.dumps(document), encoding="utf-8")
    (root / "README.md").write_text("fixtures\n", encoding="utf-8")
    return {
        relative: hashlib.sha256((root / relative).read_bytes()).hexdigest()
        for relative in ("README.md", "transport/encode.json")
    }


def test_manifest_pins_the_spec_release() -> None:
    manifest = spec.read_manifest()
    assert manifest["tag"] == "spec-v0.2.1"
    assert manifest["specVersion"] == "0.2.1"
    assert manifest["tarballSha256"] == (
        "f5b93fe5c2adb1f988ecce142e71fb499567db512760e8f9fe3e0e97c4f32d73"
    )
    for stem in TRANSPORT_FILES:
        assert len(manifest["files"][f"transport/{stem}.json"]) == 64


@pytest.mark.parametrize("layout", ["spec", "conformance"])
def test_root_accepts_both_layouts(tmp_path: Path, layout: str) -> None:
    root = tmp_path / "conformance"
    write_fixtures(root)
    base = tmp_path if layout == "spec" else root
    assert spec.conformance_root(base) == root


def test_root_without_transport_fails(tmp_path: Path) -> None:
    with pytest.raises(spec.FixtureError, match="neither"):
        spec.conformance_root(tmp_path)


def test_verify_accepts_matching_files(tmp_path: Path) -> None:
    spec.verify(tmp_path, write_fixtures(tmp_path))


def test_verify_rejects_a_changed_file(tmp_path: Path) -> None:
    files = write_fixtures(tmp_path)
    (tmp_path / "transport" / "encode.json").write_text("{}", encoding="utf-8")
    with pytest.raises(spec.FixtureError, match=r"transport/encode\.json: sha256 [0-9a-f]{64}"):
        spec.verify(tmp_path, files)


def test_verify_rejects_a_missing_file(tmp_path: Path) -> None:
    files = write_fixtures(tmp_path)
    (tmp_path / "README.md").unlink()
    with pytest.raises(spec.FixtureError, match=r"README\.md: missing"):
        spec.verify(tmp_path, files)


def test_verify_rejects_a_file_that_is_not_pinned(tmp_path: Path) -> None:
    files = write_fixtures(tmp_path)
    (tmp_path / "transport" / "extra.json").write_text("{}", encoding="utf-8")
    with pytest.raises(spec.FixtureError, match=r"transport/extra\.json: not pinned"):
        spec.verify(tmp_path, files)


def test_cases_have_the_ids_the_gate_looks_for(tmp_path: Path) -> None:
    write_fixtures(tmp_path, [{"name": "a-b", "description": "d", "input": 1, "expected": 2}])
    [case] = spec.load_cases("transport/encode.json", root=tmp_path)
    assert case == spec.Case(id="encode/a-b", name="a-b", description="d", input=1, expected=2)


@pytest.mark.parametrize(
    ("cases", "message"),
    [
        ([], "no cases"),
        (
            [{"name": "x", "input": 0, "expected": 0}, {"name": "x", "input": 0, "expected": 0}],
            "duplicate",
        ),
    ],
)
def test_bad_case_lists_fail(tmp_path: Path, cases: list[dict[str, object]], message: str) -> None:
    write_fixtures(tmp_path, cases)
    with pytest.raises(spec.FixtureError, match=message):
        spec.load_cases("transport/encode.json", root=tmp_path)


def test_fixtures_of_another_spec_version_fail(tmp_path: Path) -> None:
    write_fixtures(tmp_path)
    with pytest.raises(spec.FixtureError, match=r"not 0\.3\.0"):
        spec.load_cases("transport/encode.json", root=tmp_path, spec_version="0.3.0")


@pytest.fixture
def uncached_root() -> Iterator[None]:
    spec.pinned_root.cache_clear()
    yield
    spec.pinned_root.cache_clear()


@pytest.mark.usefixtures("uncached_root")
def test_unset_spec_dir_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AUDITSTREAM_SPEC_DIR", raising=False)
    with pytest.raises(env.MissingEnvironmentError, match="AUDITSTREAM_SPEC_DIR is not set"):
        spec.pinned_root()


@pytest.mark.usefixtures("uncached_root")
def test_spec_dir_with_wrong_fixtures_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_fixtures(tmp_path / "conformance")
    monkeypatch.setenv("AUDITSTREAM_SPEC_DIR", str(tmp_path))
    with pytest.raises(spec.FixtureError, match=r"do not match conformance\.json"):
        spec.pinned_root()


@pytest.mark.parametrize(
    ("name", "value", "accessor"),
    [
        ("AUDITSTREAM_TEST_DSN", "", env.test_dsn),
        ("AUDITSTREAM_TEST_POOLER", "pgpool", env.pooler),
        ("AUDITSTREAM_TEST_PG_MAJOR", "14", env.pg_major),
        ("AUDITSTREAM_TEST_PG_MAJOR", "nineteen", env.pg_major),
        ("AUDITSTREAM_ENGINE_BIN", "/nonexistent/auditstream", env.engine_bin),
    ],
)
def test_bad_environment_fails(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, accessor: object
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(env.MissingEnvironmentError, match=name):
        accessor()  # type: ignore[operator]


def test_good_environment_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUDITSTREAM_TEST_POOLER", "pgbouncer")
    monkeypatch.setenv("AUDITSTREAM_TEST_PG_MAJOR", "15")
    assert env.pooler() == "pgbouncer"
    assert env.pg_major() == 15


@pytest.mark.parametrize(
    "path",
    ["tests/unit/test_templates_py314.py", "tests/integration/deep/test_templates_py314.py"],
)
def test_template_modules_are_collected_on_314_only(path: str) -> None:
    ignored = any(
        fnmatch.fnmatch(f"/repo/{path}", f"/repo/tests/{pattern}")
        for pattern in conftest.collect_ignore_glob
    )
    assert ignored is (sys.version_info < (3, 14))


def test_other_modules_are_always_collected() -> None:
    pattern = f"/repo/tests/{conftest.PY314_ONLY}"
    assert not fnmatch.fnmatch("/repo/tests/unit/test_templates.py", pattern)
