"""Fail when a PostgreSQL log shows a tagged statement that was prepared on the server.

With log_statement = all, an extended-protocol execution is logged as `execute <name>: <sql>`,
and an unnamed one as `execute <unnamed>: <sql>`. A named execution, or a SQL-level PREPARE,
whose text carries the tag means that a tagged statement was prepared: the SDK must never do it.
A PREPARE is found anywhere in a simple-query entry (`statement:`) or in an unnamed
extended-protocol entry (`execute <unnamed>:`), after a comment, or after another statement and a
`;`. The unnamed entry matters: psycopg 3 sends SQL text through the extended protocol, so a
SQL-level PREPARE it sends is logged as `execute <unnamed>: PREPARE ...`, never as `statement:`.
That can flag a tagged statement that only mentions PREPARE in a literal: the scan errs on the
side of failing.

No log, or a log without any statement (log_statement not applied), fails too: the scan would
find nothing there whatever the SDK did.

    python scripts/ci/check_prepared.py <postgresql.log>...
"""

import re
import sys
from pathlib import Path

TAG = "auditstream" + "="
NAMED = re.compile(r"\bLOG:\s+(?:duration: [\d.]+ ms\s+)?execute (?!<unnamed>)[^:\s]+:")
LOGGED = re.compile(r"\bLOG:\s+(?:duration: [\d.]+ ms\s+)?(?:statement|execute [^:\s]+):")
PREPARE = re.compile(
    r"\b(?:statement|execute <unnamed>):.*\bPREPARE\s+\w", re.IGNORECASE | re.DOTALL
)


def entries(text: str) -> list[str]:
    """Log entries: each starts with the `@@` of log_line_prefix, continuation lines follow."""
    return [entry for entry in re.split(r"^(?=@@)", text, flags=re.MULTILINE) if entry]


def main(paths: list[str]) -> int:
    if not paths:
        print("no PostgreSQL log given")
        return 1
    logged = {path: entries(Path(path).read_text(errors="replace")) for path in paths}
    silent = [path for path, found in logged.items() if not any(map(LOGGED.search, found))]
    if silent:
        print(f"no statement logged (is log_statement = all?) in: {', '.join(silent)}")
        return 1
    hits = [
        f"{path}: {entry[:400]}"
        for path, found in logged.items()
        for entry in found
        if TAG in entry and (NAMED.search(entry) or PREPARE.search(entry))
    ]
    print(f"{len(hits)} tagged statement(s) prepared on the server")
    for hit in hits[:20]:
        print(hit)
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
