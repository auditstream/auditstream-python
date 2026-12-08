"""What the trailing comment run of a statement holds, for tests of tagging.

The run is found with the SDK's lexer, and each comment readers could extract (closed, no `/`)
is parsed as readers parse it (strict, then escaped). The conformance checks of
`active-scope.json` (`auditstream_keys`, `kept_pairs`) count on this.
"""

from __future__ import annotations

from auditstream._lexer import scan_tail
from auditstream._sqlcommenter import AUDITSTREAM_KEY, read_pairs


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
