"""The trailing comment transport of `spec/transport.md`.

`encode` gives the unpadded base64url value of the `auditstream` key. `decode_sql` reads a
statement as the database reader does. The statement functions (`tag_sql`, `retag_sql`,
`outgoing`) build on them.
"""

from __future__ import annotations

import base64
import json
import re
from decimal import Decimal
from typing import Literal, NamedTuple, TypeAlias

from auditstream._lexer import (
    SQL_WHITESPACE,
    TAIL_WINDOW,
    CommentSpan,
    TailInfo,
    has_marker,
    in_tail_window,
    may_end_in_quote,
    may_end_with_run,
    scan_tail,
)
from auditstream._model import ACTOR_TYPES, MAX_PAYLOAD_BYTES, Actor, Context, Scope
from auditstream._scope import _current
from auditstream._sqlcommenter import AUDITSTREAM_KEY, find_tag, read_pairs
from auditstream.errors import UnsupportedQueryError

__all__ = [
    "Decoded",
    "DecodedJSON",
    "Outgoing",
    "decode_sql",
    "encode",
    "is_tagged",
    "outgoing",
    "retag_sql",
    "tag_sql",
]

# The longest unpadded base64url value of the `auditstream` key: `ceil(512 * 4 / 3)`.
_MAX_ENCODED_CHARS = 683

#: A JSON value as `decode_sql` returns it. Numbers with a fraction or an exponent are
#: `Decimal`, so they keep the exact value that PostgreSQL's `jsonb` keeps (`1.50`, `1e400`):
#: a `float` would round them or overflow to `inf`, and `decode_sql` must report what the
#: reader records. It is `JSONValue` (DESIGN 1.6) plus `Decimal`, public so callers can
#: annotate what they read; a deliberate deviation recorded in PROGRESS.md.
DecodedJSON: TypeAlias = (
    "str | int | Decimal | bool | list[DecodedJSON] | dict[str, DecodedJSON] | None"
)


class Decoded(NamedTuple):
    """What a database reader records for a statement's trailing comment."""

    #: The actor object without its `context`; `None` when absent or invalid.
    actor: dict[str, DecodedJSON] | None
    #: The `context` object of the payload; `None` when there is none.
    context: dict[str, DecodedJSON] | None
    #: `"comment"`, `"invalid"` (an `auditstream` key that is malformed), or `None` (no key).
    actor_source: Literal["comment", "invalid"] | None


_ABSENT = Decoded(None, None, None)
_INVALID = Decoded(None, None, "invalid")

#: `rtrim(…, E' \t\n\r\f\x0b;')` of the reader.
_TRAILING = " \t\n\r\x0c\x0b;"
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
_CONTEXT_KEYS = ("requestId", "source", "ip", "userAgent")

# The limits of PostgreSQL's `numeric`, which holds every number of a `jsonb` value
# (`numeric.c`): an exponent of at most INT_MAX / 2 either way, at most 16,383 digits after the
# point, and a most significant digit at most 131,071 places before it. Ported from the
# TypeScript SDK. PostgreSQL 16 to 19 accept an exponent of exactly INT_MAX / 2, which only a
# zero can carry (`0e1073741823`); PostgreSQL 15 rejects it, and `decode_sql` reads as 16 does.
_PG_EXPONENT_LIMIT = 1_073_741_823
_PG_MAX_DSCALE = 16_383
_PG_MAX_MSD_POSITION = 131_071


def encode(actor: Actor, context: Context | None = None) -> str:
    """The unpadded base64url of the canonical JSON of `actor` and `context`
    ("Canonical JSON and base64url encoding"). Raises `InvalidActorError`,
    `InvalidContextError` or `PayloadTooLargeError`."""
    return Scope.build(actor, context).encoded


class _Malformed(ValueError):
    """The decoded payload is not a value that PostgreSQL's `::jsonb` accepts."""


def _pg_number(token: str) -> Decimal:
    """`parse_float`: a number with a fraction or an exponent, rejected outside `numeric`."""
    mantissa, has_exponent, exponent_text = token.lower().partition("e")
    exponent = int(exponent_text) if has_exponent else 0
    if abs(exponent) > _PG_EXPONENT_LIMIT:
        raise _Malformed("exponent out of range")
    whole, _, fraction = mantissa.lstrip("-").partition(".")
    if max(0, len(fraction) - exponent) > _PG_MAX_DSCALE:
        raise _Malformed("too many digits after the point")
    digits = (whole + fraction).lstrip("0")
    if digits and len(digits) - len(fraction) - 1 + exponent > _PG_MAX_MSD_POSITION:
        raise _Malformed("too many digits before the point")
    return Decimal(token)


def _no_constant(name: str) -> DecodedJSON:
    raise _Malformed(f"{name} is not JSON")


def _check_text(value: str) -> None:
    """PostgreSQL rejects `\\u0000` and an unpaired surrogate escape in `jsonb` text."""
    if "\x00" in value or any("\ud800" <= ch <= "\udfff" for ch in value):
        raise _Malformed("NUL or lone surrogate")


def _check_value(value: DecodedJSON) -> None:
    if isinstance(value, str):
        _check_text(value)
    elif isinstance(value, list):
        for item in value:
            _check_value(item)
    # Objects were checked by their own hook call.


def _object(pairs: list[tuple[str, DecodedJSON]]) -> dict[str, DecodedJSON]:
    """`object_pairs_hook`: every key and value is checked, also those of a duplicate key
    that the result drops. The last duplicate wins, as in `jsonb`."""
    for key, value in pairs:
        _check_text(key)
        _check_value(value)
    return dict(pairs)


def _parse_json(text: str) -> DecodedJSON:
    value: DecodedJSON = json.loads(
        text, object_pairs_hook=_object, parse_float=_pg_number, parse_constant=_no_constant
    )
    _check_value(value)
    return value


def _non_empty_text(value: object) -> bool:
    return isinstance(value, str) and value != ""


def _optional_text(data: dict[str, DecodedJSON], key: str) -> bool:
    return key not in data or _non_empty_text(data[key])


def _valid_principal(value: object, nested: bool) -> bool:
    """The checks of the reader for an actor (`nested=False`) or its `onBehalfOf`."""
    if not isinstance(value, dict):
        return False
    kind = value.get("type")
    if not (isinstance(kind, str) and kind in ACTOR_TYPES and _non_empty_text(value.get("id"))):
        return False
    if not _optional_text(value, "tenant"):
        return False
    if nested:
        return "onBehalfOf" not in value
    return "onBehalfOf" not in value or _valid_principal(value["onBehalfOf"], nested=True)


def _payload_bytes(raw: str) -> bytes | None:
    """The bytes of a raw `auditstream` value: 1 to 683 base64url characters, a length that
    is not 1 modulo 4, at most 512 bytes once decoded."""
    if not 1 <= len(raw) <= _MAX_ENCODED_CHARS or len(raw) % 4 == 1:
        return None
    if not _BASE64URL.fullmatch(raw):
        return None
    data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    return data if len(data) <= MAX_PAYLOAD_BYTES else None


def _decode_payload(raw: str) -> Decoded:
    """The value of a single `auditstream` key, checked as the reader checks it."""
    data = _payload_bytes(raw)
    if data is None:
        return _INVALID
    try:
        # Strict UTF-8; a BOM stays in the text, and `json.loads` rejects it, as `::jsonb` does.
        payload = _parse_json(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _INVALID
    if not isinstance(payload, dict) or not _valid_principal(payload, nested=False):
        return _INVALID
    if "context" not in payload:
        return Decoded(payload, None, "comment")
    context = payload.pop("context")
    if isinstance(context, dict) and all(_optional_text(context, key) for key in _CONTEXT_KEYS):
        return Decoded(payload, context, "comment")
    return _INVALID


def _trailing_comment_body(sql: str) -> str | None:
    """Steps 1 and 2 of the reader extraction algorithm, as the engine's reader runs them: the
    body of the final `/*…*/` of `right(sql, 4096)` whose body holds no `/` and whose `/*`
    does not follow `*`, after trailing whitespace and `;`."""
    tail = sql[-TAIL_WINDOW:].rstrip(_TRAILING)
    if len(tail) < 4 or not tail.endswith("*/") or "auditstream='" not in tail:
        return None
    prefix = tail[:-2]
    opening = prefix.rfind("/")
    if opening == -1 or not prefix.startswith("/*", opening):
        return None
    before = prefix[opening - 1] if opening else sql[-TAIL_WINDOW - 1 : -TAIL_WINDOW]
    if before == "*":
        return None
    return prefix[opening + 2 :]


def decode_sql(sql: str) -> Decoded:
    """What a database reader records for `sql` from its trailing comment
    ("Reader extraction algorithm for comments"). Never raises.

    A Python mirror of the engine's PostgreSQL reader, which is the authority. Like that
    reader, it does not lex the whole statement: it reads the final block comment of the last
    4,096 characters, even when that comment sits inside a `--` comment. That is why encoders
    append after a line break when the statement ends inside one.

    Numbers are read as PostgreSQL 16 to 19 read them. PostgreSQL 15 differs on one input: it
    rejects a zero with exponent 1073741823 (`0e1073741823`), which `decode_sql` accepts.
    """
    body = _trailing_comment_body(sql)
    if body is None:
        return _ABSENT
    tag = find_tag(body)
    if tag.kind == "absent":
        return _ABSENT
    if tag.value is None:
        return _INVALID
    return _decode_payload(tag.value)


def is_tagged(sql: str) -> bool:
    """`sql` ends with a comment that readers record as a valid actor."""
    return decode_sql(sql).actor_source == "comment"


# The statement functions: what a driver sends (DESIGN 2.4).


class Outgoing(NamedTuple):
    """The text a driver sends for a statement, and whether it may be prepared on the server."""

    text: str
    #: `False` whenever the text contains `auditstream=`: such a statement must never become a
    #: named or cached prepared statement ("Named prepared statements prohibition").
    may_prepare: bool


_MARKER_PREFIX = AUDITSTREAM_KEY + "="
_NEWLINES = "\n\r"


def _append(sql: str, scope: Scope, after_line_comment: bool) -> str:
    """`sql` with the scope's comment at its very end, after a space, or after a line feed
    when `sql` ends inside a `--` comment ("Comment placement and grammar")."""
    separator = "\n" if after_line_comment else " "
    return f"{sql}{separator}{scope.comment}"


_OPEN_QUOTE = (
    "the statement ends inside a string, quoted identifier or dollar quote that never closes: "
    "a tag appended there could close it and change the statement, so it is not sent (F-004)"
)


def _scan(sql: str, standard_conforming_strings: bool) -> TailInfo | None:
    """The tail of `sql`, or `None` when the cheap tests show that the scope's comment can be
    appended after a space without a scan. Raises `UnsupportedQueryError` when the text ends
    inside a quoted token: PostgreSQL rejects it as sent, and must reject it inside a scope too."""
    if not (has_marker(sql) or may_end_with_run(sql) or may_end_in_quote(sql)):
        return None
    tail = scan_tail(sql, standard_conforming_strings=standard_conforming_strings)
    if tail.ends_in_quote:
        raise UnsupportedQueryError(_OPEN_QUOTE)
    return tail


def _ends_in_line_comment(sql: str, standard_conforming_strings: bool) -> bool:
    return (
        may_end_with_run(sql)
        and scan_tail(
            sql, standard_conforming_strings=standard_conforming_strings
        ).ends_in_line_comment
    )


def tag_sql(
    sql: str, scope: Scope | None = None, *, standard_conforming_strings: bool = True
) -> str:
    """`sql` with the scope's tag appended, unless it already ends with a tag (for any actor),
    as the TypeScript SDK's `tagSql` does. `scope` defaults to `audit.current()`; `sql` itself
    when there is no scope.

    "Already ends with a tag" is decided lexically ("Comment placement and grammar"): the
    statement's last element, after its last SQL token, is a block comment that readers
    extract and record as a valid actor. A tag inside a string literal, a `--` comment or a
    look-alike comment does not count. Inside an active scope, drivers use `retag_sql`, which
    replaces a tag for another actor; `tag_sql` is for text built outside any driver.

    The result must be sent unprepared: through an `AuditConnection` or an instrumented
    connection, which never prepares text that carries a tag, or on a psycopg 3 connection with
    `prepare_threshold=None`. `prepare=False` covers `execute` only: psycopg 3's `executemany`
    prepares past `prepare_threshold`. A driver that prepares it, such as asyncpg's statement
    cache, keeps the actor in a named prepared statement ("Named prepared statements
    prohibition").

    Raises `UnsupportedQueryError` when `sql` ends inside a string, quoted identifier or
    dollar quote that never closes: PostgreSQL rejects that text, and the quote of an appended
    tag could close the string and make it run (F-004).
    """
    if scope is None:
        scope = _current.get()
        if scope is None:
            return sql
    tail = _scan(sql, standard_conforming_strings)
    if tail is None:
        return _append(sql, scope, after_line_comment=False)
    last = tail.run[-1] if tail.ends_with_block else None
    if last is not None and last.closed and last.slash_free and is_tagged(sql):
        # The lexically final comment is the one `decode_sql` reads (its body holds no `/`).
        return sql
    return _append(sql, scope, tail.ends_in_line_comment)


class _Edit(NamedTuple):
    """A tagged comment of the trailing run, and the text of its other pairs."""

    span: CommentSpan
    kept: list[str]


def _edits(sql: str, run: list[CommentSpan]) -> list[_Edit]:
    """The comments of the run that readers could extract and that hold an `auditstream`
    key, valid or not, parsed as readers parse them (strict, then escaped)."""
    edits: list[_Edit] = []
    for span in run:
        if not (span.closed and span.slash_free):
            continue
        body = span.body(sql)
        if _MARKER_PREFIX + "'" not in body:
            continue
        pairs = read_pairs(body)
        if pairs is None or all(pair.key != AUDITSTREAM_KEY for pair in pairs):
            continue
        kept = [body[pair.start : pair.end] for pair in pairs if pair.key != AUDITSTREAM_KEY]
        edits.append(_Edit(span, kept))
    return edits


def _readable_as(sql: str, span: CommentSpan, encoded: str) -> bool:
    """Readers extract `span` and read exactly one `auditstream` key, equal to `encoded`.

    The caller checked that `span` is the statement's last element and holds no `/`. Its `/*`
    must start the text or follow SQL whitespace: stricter than "does not follow `*`", as in
    the TypeScript SDK.
    """
    if span.start and sql[span.start - 1] not in SQL_WHITESPACE:
        return False
    if not in_tail_window(sql, span.start):
        return False
    tag = find_tag(span.body(sql))
    return tag.kind == "found" and tag.value == encoded


def _dropped_start(sql: str, floor: int, span: CommentSpan, ends_statement: bool) -> int:
    """Where the text dropped with an emptied comment starts: the comment and the whitespace
    before it, never before `floor`. When more than whitespace follows the comment, the scan
    back stops at a line break, so the line break that ends a `--` comment stays and the text
    after it is not pulled into that comment (TypeScript `startOfDroppedComment`).
    `ends_statement`: only whitespace follows the comment."""
    start = span.start
    while start > floor:
        before = sql[start - 1]
        if before not in SQL_WHITESPACE or (not ends_statement and before in _NEWLINES):
            break
        start -= 1
    return start


def _skip_whitespace(sql: str, index: int) -> int:
    length = len(sql)
    while index < length and sql[index] in SQL_WHITESPACE:
        index += 1
    return index


def _remove_tags(sql: str, edits: list[_Edit]) -> str:
    """`sql` with every `auditstream` pair of `edits` removed: a comment keeps its other pairs
    byte for byte, and a comment left without pairs goes with the whitespace before it."""
    parts: list[str] = []
    cursor = 0
    # Where the text ends but for trailing whitespace, found once: a comment ending there ends
    # the statement. Slicing the rest of the text for each comment was quadratic (F-002).
    content_end = len(sql.rstrip(SQL_WHITESPACE))
    for span, kept in edits:
        if kept:
            parts.append(sql[cursor : span.start])
            parts.append("/*" + ",".join(kept) + "*/")
            cursor = span.end
            continue
        start = _dropped_start(sql, cursor, span, ends_statement=span.end >= content_end)
        parts.append(sql[cursor:start])
        # When the line break before the comment stays, drop the whitespace after the comment
        # instead, so the text that followed it starts the next line as before.
        if start > 0 and sql[start - 1] in _NEWLINES:
            cursor = _skip_whitespace(sql, span.end)
        else:
            cursor = span.end
    parts.append(sql[cursor:])
    return "".join(parts)


def retag_sql(sql: str, scope: Scope, *, standard_conforming_strings: bool = True) -> str:
    """`sql` as a driver sends it inside `scope`: the comment that readers extract carries the
    scope's actor ("Statements that already carry a tag").

    `sql` comes back unchanged only when its final comment, which readers extract, already
    carries the scope's encoding and no other comment of the trailing run holds an
    `auditstream` key. Otherwise every `auditstream` pair of the trailing comments is removed
    (other pairs, such as `traceparent`, stay), and the scope's comment is appended, so the
    statement ends with exactly one `auditstream` key. Tags inside string literals, quoted
    identifiers, dollar quotes, `--` comments, comments holding `/`, or before the last SQL
    token are left as they are: readers never extract them.

    `standard_conforming_strings` is the server setting: when it is off, a backslash escapes
    in every `'…'` string.

    The result must be sent unprepared: through an `AuditConnection` or an instrumented
    connection, which never prepares text that carries a tag, or on a psycopg 3 connection with
    `prepare_threshold=None`. `prepare=False` covers `execute` only: psycopg 3's `executemany`
    prepares past `prepare_threshold`. A driver that prepares it, such as asyncpg's statement
    cache, keeps the actor in a named prepared statement ("Named prepared statements
    prohibition").

    Raises `UnsupportedQueryError` when `sql` ends inside a string, quoted identifier or
    dollar quote that never closes, as `tag_sql` does.
    """
    tail = _scan(sql, standard_conforming_strings)
    if tail is None:
        # No comment follows the last token and the text does not end inside a `--` comment
        # or a quoted token.
        return _append(sql, scope, after_line_comment=False)
    edits = _edits(sql, tail.run)
    if (
        len(edits) == 1
        and tail.ends_with_block
        and edits[0].span == tail.run[-1]
        and _readable_as(sql, edits[0].span, scope.encoded)
    ):
        return sql
    stripped = _remove_tags(sql, edits) if edits else sql
    if edits:
        after_line_comment = _ends_in_line_comment(stripped, standard_conforming_strings)
    else:
        after_line_comment = tail.ends_in_line_comment
    return _append(stripped, scope, after_line_comment)


def outgoing(
    sql: str, scope: Scope | None, *, standard_conforming_strings: bool = True
) -> Outgoing:
    """What a driver sends for `sql` (DESIGN 3.1): the one function every integration calls.

    Inside a scope, the text of `retag_sql`, never prepared; like `retag_sql`, it raises
    `UnsupportedQueryError` for text that ends inside an unterminated quoted token. Outside a
    scope, `sql` unchanged (an existing tag is kept), prepared only when it does not contain
    `auditstream=` at all: a statement that may carry a tag never becomes a prepared statement,
    whatever the driver's preparation threshold ("Named prepared statements prohibition").
    """
    if scope is None:
        return Outgoing(sql, _MARKER_PREFIX not in sql)
    text = retag_sql(sql, scope, standard_conforming_strings=standard_conforming_strings)
    return Outgoing(text, may_prepare=False)
