#!/usr/bin/env bash
# Install the uv that .github/uv-requirements.txt pins, checked against its hashes (F-058), in a
# venv of its own, and put it on the PATH of the job's next steps. Needs python3 with venv and
# ensurepip (python3-venv on Debian), which GitHub's ubuntu runners have.
set -Eeuo pipefail

venv="${RUNNER_TEMP:?}/uv"
python3 -m venv "$venv"
"$venv/bin/pip" install --quiet --disable-pip-version-check --no-deps --require-hashes \
  -r "$(dirname "$0")/../../.github/uv-requirements.txt"
"$venv/bin/uv" --version
echo "$venv/bin" >>"${GITHUB_PATH:?}"
