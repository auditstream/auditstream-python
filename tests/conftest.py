"""Configuration shared by every test directory.

Template-string tests use the t-string syntax of Python 3.14, which older versions cannot parse.
They live in modules named `*_py314.py`, left out of collection before 3.14. That is not a skip:
on 3.14 they are collected and must pass. The pattern is matched against the full path, and `*`
crosses directories, so it covers every subdirectory of `tests/`.
"""

import sys

# One registration of the shared fixtures, so that session fixtures run once per session.
pytest_plugins = ["tests.support.fixtures"]

PY314_ONLY = "*_py314.py"

collect_ignore_glob = [] if sys.version_info >= (3, 14) else [PY314_ONLY]
