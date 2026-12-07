"""F-057: the extras whose integrations rely on private or major-version behavior (psycopg's
`prepare_threshold` meaning and `_convert_query`, Flask's `request_ctx`, `error_handler_spec`
and `teardown_request_funcs`) must not resolve to an untested major version."""

from __future__ import annotations

from importlib.metadata import requires

import pytest
from packaging.requirements import Requirement


def _extra_requirement(name: str) -> Requirement:
    for line in requires("auditstream-sdk") or []:
        req = Requirement(line)
        if req.name == name and req.marker is not None and req.marker.evaluate({"extra": name}):
            return req
    raise AssertionError(f"no {name} requirement in the installed metadata")


@pytest.mark.parametrize(("name", "untested"), [("psycopg", "4.0.0"), ("flask", "4.0.0")])
def test_the_extra_has_an_upper_bound(name: str, untested: str) -> None:
    req = _extra_requirement(name)
    assert not req.specifier.contains(untested, prereleases=False), (
        f"{name} extra is {req.specifier}: it accepts {untested}"
    )
