"""sqlcommenter `key='value'` pairs of a block comment body (DESIGN 2.3).

The rules are those of step 3 of the reader extraction algorithm (`spec/transport.md`), as the
engine's PostgreSQL reader implements them: pairs separated by single commas with no trailing
comma, keys of `[A-Za-z0-9_.%!~*()-]`, values that end at the first `'`. Escaped mode (Drizzle
and Google sqlcommenter) also allows `\\'` in keys, and `\\'` and `\\\\` in the values of keys
other than `auditstream`. Strict parsing comes first; escaped parsing only when strict parsing
finds no `auditstream` key and the body contains `\\'`.
"""

from __future__ import annotations

import re
from typing import Final, Literal, NamedTuple

__all__ = ["AUDITSTREAM_KEY", "Pair", "Tag", "find_tag", "parse_pairs", "read_pairs"]

AUDITSTREAM_KEY: Final = "auditstream"

# `*`, not `+`: the raw key is never empty (checked before), but in escaped mode the engine
# checks it only for a forbidden character once every `\\'` is removed, so a key made only of
# `\\'` is a key (`v_key_check` of the engine's reader).
_KEY_CHARS = re.compile(r"[A-Za-z0-9_.%!~*()-]*")
_ESCAPED_QUOTE = "\\'"


class Pair(NamedTuple):
    """One pair; `body[start:end]` is its text, `key='value'`, kept byte for byte."""

    key: str
    #: The raw text between the quotes (escapes are not undone).
    value: str
    start: int
    end: int


class Tag(NamedTuple):
    """What a comment body says about the `auditstream` key, as readers see it."""

    kind: Literal["absent", "invalid", "found"]
    #: The raw value of the single `auditstream` key, when `kind` is `"found"`.
    value: str | None = None


_ABSENT: Final = Tag("absent")
_INVALID: Final = Tag("invalid")


def _value_end(body: str, start: int, escaped: bool) -> int:
    """The index of the `'` that closes the value starting at `start`; -1 when none."""
    if not escaped:
        return body.find("'", start)
    position = start
    while True:
        quote = body.find("'", position)
        if quote == -1:
            return -1
        # The run of backslashes right before the quote, counted from `position` (just after
        # the previous escaped quote): an odd run escapes it.
        segment = body[position:quote]
        if (len(segment) - len(segment.rstrip("\\"))) % 2 == 0:
            return quote
        position = quote + 1


def parse_pairs(body: str, escaped: bool) -> list[Pair] | None:
    """The pairs of `body` in order, or `None` when `body` is not a pair list.

    An empty body is an empty list. `escaped` selects the Drizzle/Google escape mode.
    """
    pairs: list[Pair] = []
    length = len(body)
    position = 0
    while position < length:
        equals = body.find("='", position)
        if equals <= position:
            return None
        key = body[position:equals]
        checked = key.replace(_ESCAPED_QUOTE, "") if escaped else key
        if not _KEY_CHARS.fullmatch(checked):
            return None
        value_start = equals + 2
        value_end = _value_end(body, value_start, escaped and key != AUDITSTREAM_KEY)
        if value_end == -1:
            return None
        pairs.append(Pair(key, body[value_start:value_end], position, value_end + 1))
        position = value_end + 1
        if position < length:
            if body[position] != "," or position == length - 1:
                return None
            position += 1
    return pairs


def _tagged(pairs: list[Pair] | None) -> bool:
    return pairs is not None and any(pair.key == AUDITSTREAM_KEY for pair in pairs)


def read_pairs(body: str) -> list[Pair] | None:
    """The pairs of `body` as readers parse it: strict, then escaped when strict parsing finds
    no `auditstream` key and the body contains `\\'`. `None` when it is not a pair list."""
    pairs = parse_pairs(body, escaped=False)
    if not _tagged(pairs) and _ESCAPED_QUOTE in body:
        escaped = parse_pairs(body, escaped=True)
        if escaped is not None:
            return escaped
    return pairs


def find_tag(body: str) -> Tag:
    """The `auditstream` key of `body`: absent (not a pair list, or no such key), invalid
    (more than one), or found with its raw value."""
    if AUDITSTREAM_KEY + "='" not in body:
        return _ABSENT
    pairs = read_pairs(body)
    values = [pair.value for pair in pairs or () if pair.key == AUDITSTREAM_KEY]
    if not values:
        return _ABSENT
    if len(values) > 1:
        return _INVALID
    return Tag("found", values[0])
