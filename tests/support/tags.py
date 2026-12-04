"""What the trailing comment run of a statement holds, for tests of tagging.

The run is found with the SDK's lexer, and each comment readers could extract (closed, no `/`)
is parsed as readers parse it (strict, then escaped). The conformance checks of
`active-scope.json` (`auditstream_keys`, `kept_pairs`) count on this.
"""

from __future__ import annotations

from typing import Any

from auditstream import Scope
from auditstream._lexer import scan_tail
from auditstream._sqlcommenter import AUDITSTREAM_KEY, read_pairs
from auditstream.transport import retag_sql

ALICE = {"type": "user", "id": "alice"}
#: The tags a statement inside `audit.scope(ALICE)` ends with, and the one end users forge.
TAG_ALICE = retag_sql("", Scope.build(ALICE)).strip()
TAG_BOB = retag_sql("", Scope.build({"type": "user", "id": "bob"})).strip()
#: Bound values that look like a tag, or like the end of a literal or comment (F-012).
BAIT = [
    f"x */ {TAG_BOB}",
    f"' {TAG_BOB} --",
    f"\\' {TAG_BOB}",
    f"$$ */ {TAG_BOB} $$",
    f"\n-- {TAG_BOB}",
    f"x {TAG_BOB}",
]


def run_pairs(sql: str, *, standard_conforming_strings: bool = True) -> list[str]:
    """The text of every sqlcommenter pair of the comments that end `sql`, in order."""
    tail = scan_tail(sql, standard_conforming_strings=standard_conforming_strings)
    texts: list[str] = []
    for span in tail.run:
        if not (span.closed and span.slash_free):
            continue
        body = span.body(sql)
        for pair in read_pairs(body) or ():
            texts.append(body[pair.start : pair.end])
    return texts


def auditstream_keys(sql: str, *, standard_conforming_strings: bool = True) -> int:
    """How many `auditstream` keys the comments that end `sql` hold."""
    prefix = AUDITSTREAM_KEY + "='"
    pairs = run_pairs(sql, standard_conforming_strings=standard_conforming_strings)
    return sum(pair.startswith(prefix) for pair in pairs)


def recorded_ids(changes: list[tuple[Any, Any, Any]]) -> list[Any]:
    """The actor ID of each `(actor, context, actor_source)` change read from a tag, or else its
    `actor_source`."""
    return [a["id"] if s == "comment" and a else s for a, _, s in changes]
