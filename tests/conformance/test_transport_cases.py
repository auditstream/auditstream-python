"""The transport fixtures through the Python functions alone (DESIGN 2.6).

Fast feedback on every supported Python: `decode_sql` must record what the fixture says the
database reader records. The authority for these cases is the run against PostgreSQL in
`test_transport_conformance.py`; this module only checks that the Python mirror agrees.

It lives in `tests/conformance/`, not `tests/unit/`, because it reads the pinned fixtures from
`AUDITSTREAM_SPEC_DIR`, which only the database legs of the gate set.
"""

from __future__ import annotations

import pytest

from auditstream.transport import Decoded, decode_sql, is_tagged
from tests.support import spec


@pytest.mark.parametrize("case", spec.case_params("transport/decode.json"))
def test_python_decoder(case: spec.Case) -> None:
    expected = case.expected
    decoded = decode_sql(case.input["sql"])
    assert decoded == Decoded(expected["actor"], expected["context"], expected["actor_source"])
    assert is_tagged(case.input["sql"]) is (expected["actor_source"] == "comment")
