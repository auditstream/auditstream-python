"""The transport fixtures through the Python functions alone (DESIGN 2.6).

Fast feedback on every supported Python: `decode_sql` must record what the fixture says the
database reader records, and `outgoing` must send what `active-scope.json` asks of a driver.
The authority for these cases is the run against PostgreSQL in
`test_transport_conformance.py`; this module only checks that the Python functions agree.

It lives in `tests/conformance/`, not `tests/unit/`, because it reads the pinned fixtures from
`AUDITSTREAM_SPEC_DIR`, which only the database legs of the gate set.
"""

from __future__ import annotations

import pytest

from auditstream import Scope
from auditstream.transport import Decoded, decode_sql, is_tagged, outgoing
from tests.support import spec
from tests.support.tags import auditstream_keys, run_pairs


@pytest.mark.parametrize("case", spec.case_params("transport/decode.json"))
def test_python_decoder(case: spec.Case) -> None:
    expected = case.expected
    decoded = decode_sql(case.input["sql"])
    assert decoded == Decoded(expected["actor"], expected["context"], expected["actor_source"])
    assert is_tagged(case.input["sql"]) is (expected["actor_source"] == "comment")


@pytest.mark.parametrize("case", spec.case_params("transport/active-scope.json"))
def test_python_active_scope(case: spec.Case) -> None:
    """ "Statements that already carry a tag", through `outgoing` as a driver calls it."""
    sql = case.input["sql"]
    actor = case.input["active_actor"]
    scope = None if actor is None else Scope.from_payload(actor)
    expected = case.expected

    sent = outgoing(sql, scope)

    decoded = decode_sql(sent.text)
    assert decoded.actor == expected["actor"]
    assert decoded.actor_source == expected["actor_source"]
    assert auditstream_keys(sent.text) == expected["auditstream_keys"]
    pairs = run_pairs(sent.text)
    for kept in expected["kept_pairs"]:
        assert kept in pairs
    # `may_send_unchanged`: the SDK sends such a statement unchanged, and changes every other.
    assert (sent.text == sql) is expected["may_send_unchanged"]
    # Every case's text carries a tag once sent: it is never prepared on the server.
    assert sent.may_prepare is False
