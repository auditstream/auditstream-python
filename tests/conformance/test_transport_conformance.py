"""The transport conformance cases of the pinned specification (`spec/conformance/transport`).

Each case is one test, `test_case[<file-stem>/<case-name>]`. `encode.json` needs no database:
`Scope.from_payload` builds the payload, and its canonical JSON, base64url and comment must
equal the expected bytes, or it must raise the error class the case names.

The `capture/*.json` files are the engine's layer ("Skipping inapplicable cases" in the
conformance README): they are pinned and hash-checked by `test_fixtures.py`, and not run here.
"""

from __future__ import annotations

import pytest

from auditstream import (
    AuditstreamError,
    InvalidActorError,
    InvalidContextError,
    PayloadTooLargeError,
    Scope,
)
from tests.support import spec

ENCODE_ERRORS: dict[str, type[AuditstreamError]] = {
    "invalid_actor": InvalidActorError,
    "invalid_context": InvalidContextError,
    "payload_too_large": PayloadTooLargeError,
}


def run_encode(case: spec.Case) -> None:
    payload = case.input["actor"]
    expected = case.expected
    if "error" in expected:
        error = ENCODE_ERRORS[expected["error"]]
        with pytest.raises(AuditstreamError) as raised:
            Scope.from_payload(payload)
        assert type(raised.value) is error
        return
    scope = Scope.from_payload(payload)
    assert scope.json.encode("utf-8") == expected["canonical_json"].encode("utf-8")
    assert scope.encoded == expected["encoded"]
    assert scope.comment == expected["comment"]


RUNNERS = {"encode": run_encode}


@pytest.mark.parametrize("case", spec.case_params("transport/encode.json"))
def test_case(case: spec.Case) -> None:
    RUNNERS[case.id.split("/", 1)[0]](case)
