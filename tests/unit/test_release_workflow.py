"""The release and CI workflows, read as text (PyYAML is not a dependency).

F-056: release.yml must not publish a version that has not passed the database legs of CI, nor
one whose commit is not on main. F-058: uv and the build backend are installed only from hashed
requirements, the publish job runs no step but pinned actions, and every action is pinned by
commit.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
RELEASE = WORKFLOWS / "release.yml"
CI = WORKFLOWS / "ci.yml"
BUILD = "uv build --build-constraints scripts/ci/build-constraints.txt --require-hashes"


def _job_block(text: str, job: str) -> str:
    match = re.search(rf"(?ms)^  {re.escape(job)}:\n(.*?)(?=^  \S|\Z)", text)
    assert match, f"no job {job!r} in {RELEASE}"
    return match.group(1)


def test_release_publishes_only_after_the_full_ci() -> None:
    release = RELEASE.read_text(encoding="utf-8")
    verify = _job_block(release, "verify")
    publish = _job_block(release, "publish")

    assert "uses: ./.github/workflows/ci.yml" in _job_block(release, "ci")
    assert re.search(r"(?m)^    needs: \[ci, verify\]$", publish), (
        "release.yml publishes without waiting for the full CI of the tagged commit"
    )
    # An `if:` (always(), !cancelled()) would publish after a failed or skipped need.
    assert not re.search(r"(?m)^    if:", publish)
    assert 'git merge-base --is-ancestor "$GITHUB_SHA" origin/main' in verify
    assert "fetch-depth: 0" in verify


def test_release_publishes_the_files_ci_tested() -> None:
    # The wheel job of ci.yml uploads, on a tag, the dist it built and tested; release.yml builds
    # nothing and publishes that artifact.
    release = RELEASE.read_text(encoding="utf-8")
    wheel = _job_block(CI.read_text(encoding="utf-8"), "wheel")
    upload = wheel[wheel.rindex("      - if: startsWith(github.ref, 'refs/tags/v')") :]
    assert "uses: actions/upload-artifact@" in upload
    assert "name: dist" in upload
    assert "path: ${{ runner.temp }}/dist/" in upload
    assert "uv build" not in release
    publish = _job_block(release, "publish")
    assert "uses: actions/download-artifact@" in publish
    assert "name: dist" in publish


def test_ci_is_callable_when_release_relies_on_it() -> None:
    assert re.search(r"(?m)^  workflow_call:$", CI.read_text(encoding="utf-8"))


def test_uv_and_the_build_backend_are_hashed() -> None:
    for workflow in (RELEASE, CI):
        text = workflow.read_text(encoding="utf-8")
        assert "pipx" not in text, workflow
        assert not re.search(r"(?<!uv )pip install", text), workflow
        # Every build goes through the hashed build constraints.
        assert text.count("uv build") == text.count(BUILD), workflow
        # Every action is pinned by a full commit SHA.
        for action in re.findall(r"uses: (\S+)", text):
            assert action.startswith("./") or re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", action)
    assert BUILD in CI.read_text(encoding="utf-8")
    assert "--require-hashes" in (ROOT / "scripts" / "ci" / "install-uv.sh").read_text()
    for name in (".github/uv-requirements.txt", "scripts/ci/build-constraints.txt"):
        text = (ROOT / name).read_text(encoding="utf-8")
        pins = re.findall(r"(?m)^[\w-]+==\S+ \\$", text)
        hashed = re.findall(r"(?m)^[\w-]+==\S+ \\\n    --hash=sha256:[0-9a-f]{64}", text)
        assert pins, name
        assert len(hashed) == len(pins), name


def test_publish_job_installs_nothing() -> None:
    publish = _job_block(RELEASE.read_text(encoding="utf-8"), "publish")
    assert "run:" not in publish
    assert "uses: pypa/gh-action-pypi-publish@" in publish
