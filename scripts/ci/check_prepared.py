"""Fail when a PostgreSQL log shows a tagged statement that was prepared on the server.

With log_statement = all, an extended-protocol execution is logged as `execute <name>: <sql>`,
and an unnamed one as `execute <unnamed>: <sql>`. A named execution, or a SQL-level PREPARE,
whose text carries the tag means that a tagged statement was prepared: the SDK must never do it.

    python scripts/ci/check_prepared.py <postgresql.log>...
"""

import re
import sys
from pathlib import Path

TAG = "auditstream" + "="
NAMED = re.compile(r"\bLOG:\s+(?:duration: [\d.]+ ms\s+)?execute (?!<unnamed>)[^:\s]+:")
PREPARE = re.compile(r"\bstatement:\s*PREPARE\b", re.IGNORECASE)


def entries(text: str) -> list[str]:
    """Log entries: each starts with the `@@` of log_line_prefix, continuation lines follow."""
    return [entry for entry in re.split(r"^(?=@@)", text, flags=re.MULTILINE) if entry]


def main(paths: list[str]) -> int:
    hits = [
        f"{path}: {entry[:400]}"
        for path in paths
        for entry in entries(Path(path).read_text(errors="replace"))
        if TAG in entry and (NAMED.search(entry) or PREPARE.search(entry))
    ]
    print(f"{len(hits)} tagged statement(s) prepared on the server")
    for hit in hits[:20]:
        print(hit)
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
