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


def _jobs(text: str) -> dict[str, str]:
    jobs = text[text.index("\njobs:\n") :]
    return {name: _job_block(text, name) for name in re.findall(r"(?m)^  ([\w-]+):$", jobs)}


def test_release_publishes_the_files_ci_tested() -> None:
    # The dist job of ci.yml uploads what it built, the wheel job tests that artifact, and
    # release.yml builds nothing and publishes it.
    release = RELEASE.read_text(encoding="utf-8")
    jobs = _jobs(CI.read_text(encoding="utf-8"))
    assert "uses: actions/upload-artifact@" in jobs["dist"]
    assert "path: ${{ runner.temp }}/dist/" in jobs["dist"]
    assert re.search(r"(?m)^    needs: \[dist\]$", jobs["wheel"])
    assert "uses: actions/download-artifact@" in jobs["wheel"]
    assert "uv build" not in release
    publish = _job_block(release, "publish")
    assert "uses: actions/download-artifact@" in publish
    assert "name: dist" in publish


def test_the_published_files_meet_only_hashed_code() -> None:
    # F-058: the job that uploads `dist` runs nothing unhashed between the build and the upload:
    # no pip or uv install, no pytest, no third-party action but checkout and upload-artifact.
    uploaders = {
        name: job
        for name, job in _jobs(CI.read_text(encoding="utf-8")).items()
        if "uses: actions/upload-artifact@" in job and "name: dist" in job
    }
    assert list(uploaders) == ["dist"]
    job = uploaders["dist"]
    assert not re.search(r"pip|pytest|uvx|uv (sync|run|venv|tool|add)|curl|wget", job)
    actions = {a.split("@")[0] for a in re.findall(r"uses: (\S+)", job)}
    assert actions == {"actions/checkout", "actions/upload-artifact"}
    runs = [line.strip() for line in re.findall(r"(?m)^      - run: (.*)$", job)]
    assert runs == [
        "scripts/ci/install-uv.sh",
        "|",
        'python3 scripts/ci/check_dist.py "$RUNNER_TEMP"/dist/*',
    ]
    assert BUILD in job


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


def test_the_wheel_job_runs_the_smoke_tests_with_the_extras_installed() -> None:
    # The core is checked on the bare wheel (no driver importable); the smoke tests then import
    # `auditstream.flask`, so the wheel's extras are installed before them, as the local gate does.
    wheel = _jobs(CI.read_text(encoding="utf-8"))["wheel"]
    core = wheel.index('"auditstream-sdk @ file://$wheel"')
    bare = wheel.index("find_spec('psycopg') is not None")
    extras = wheel.index('"auditstream-sdk[$extras] @ file://$wheel"')
    smoke = wheel.index("name: Smoke tests on the installed wheel")
    assert "m.metadata('auditstream-sdk').get_all('Provides-Extra')" in wheel
    assert core < bare < extras < smoke
