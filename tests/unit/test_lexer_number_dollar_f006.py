"""F-006: the lexer does not start a dollar quote right after a number or a `$n` parameter,
where PostgreSQL's scanner does. It reads the closing delimiter as opening a dollar quote that
never closes, so the SDK refuses these statements in a scope (F-004). PostgreSQL rejects each
of them as a syntax error, which `tests/integration/test_proof_f006_number_dollar_quote.py`
checks on every supported major, so the lexer needs no change. If it is made to follow
PostgreSQL here, change this test.
"""

from __future__ import annotations

import pytest

from auditstream._lexer import scan_tail
from tests.integration.test_proof_f006_number_dollar_quote import DIVERGENT


@pytest.mark.parametrize("name", DIVERGENT)
def test_lexer_reads_on_after_a_number(name: str) -> None:
    tail = scan_tail(DIVERGENT[name])
    assert tail.run == []
    assert tail.ends_in_quote
