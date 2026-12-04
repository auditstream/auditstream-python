"""A PostgreSQL lexical scan of a statement's tail (DESIGN 2.2).

One forward pass, a port of `scanSqlTail` of the TypeScript SDK. It finds the run of block
comments that follows the last SQL token, and whether the text ends inside a `--` comment. It
skips what PostgreSQL's lexer (`scan.l`) skips: string literals (`'…'`, `E'…'` with backslash
escapes and continuation, and every `'…'` when `standard_conforming_strings` is off), quoted
identifiers, dollar-quoted strings, nested block comments and `--` comments, so a comment-like
text inside any of them never counts as a comment ("Comment placement and grammar").

A string, quoted identifier or comment that never closes runs to the end of the text, and the
scan says when the text ends inside a quoted token: a `'` appended there would close a string,
so encoders refuse such text rather than tag it (F-004).

Python indexes a `str` by code point, which is what PostgreSQL's `right(…, 4096)` counts in a
UTF-8 database, so offsets here are those of the reader too.
"""

from __future__ import annotations

import re
from typing import NamedTuple

__all__ = [
    "SQL_WHITESPACE",
    "TAIL_WINDOW",
    "CommentSpan",
    "TailInfo",
    "has_marker",
    "in_tail_window",
    "may_end_in_quote",
    "may_end_with_run",
    "scan_tail",
]

#: The characters of the statement that database readers scan: `right(current_query(), 4096)`.
TAIL_WINDOW = 4096

#: `scan.l` `space` (`[ \t\n\r\f\v]`) and the `rtrim` set of the reader, without the `;`.
SQL_WHITESPACE = " \t\n\r\x0b\x0c"
_TRAILING = SQL_WHITESPACE + ";"
_NEWLINES = "\n\r"
_LINE_BREAK = re.compile(r"[\r\n]")

# Characters that cannot start a quote, a comment, whitespace or a dollar quote: runs of them
# are ordinary tokens, skipped at once. `$`, `-` and `/` are examined one at a time.
_ORDINARY = re.compile(r"[^ \t\n\r\x0b\x0c;'\"$/-]+")
_BLANKS = re.compile(r"[ \t\n\r\x0b\x0c;]+")
_BLOCK_EVENT = re.compile(r"/\*|\*/|/")
_DOLLAR_TAG = re.compile(r"\$(?:[A-Za-z_\x80-\U0010ffff][A-Za-z0-9_\x80-\U0010ffff]*)?\$")
_MARKER = "auditstream='"


class CommentSpan(NamedTuple):
    """One block comment: `sql[start:end]`, from its `/*` to after its `*/` (or the end)."""

    start: int
    end: int
    #: The comment's `*/` was found (nesting depth back to 0).
    closed: bool
    #: Its body holds no `/` and no nested comment: the only shape readers extract.
    slash_free: bool

    def body(self, sql: str) -> str:
        """The text between `/*` and `*/` (to the end of the text when not closed)."""
        return sql[self.start + 2 : self.end - 2 if self.closed else self.end]


class TailInfo(NamedTuple):
    """The comments after the last SQL token of a statement."""

    #: The block comments after the last SQL token, in order. `--` comments, whitespace and
    #: `;` may sit between them.
    run: list[CommentSpan]
    #: The text ends inside a `--` comment (no line break after it).
    ends_in_line_comment: bool
    #: The last thing before the end (ignoring whitespace and `;`) is the last block comment of
    #: `run`, not a `--` comment.
    ends_with_block: bool
    #: The text ends inside a string, quoted identifier or dollar quote that never closes.
    ends_in_quote: bool


def _is_ident_start(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ch == "_" or ch >= "\x80"


def _is_ident_cont(ch: str) -> bool:
    return _is_ident_start(ch) or ("0" <= ch <= "9") or ch == "$"


def _starts_token(sql: str, index: int) -> bool:
    """`sql[index]` begins a token: it is not the continuation of an identifier or number."""
    return index == 0 or not _is_ident_cont(sql[index - 1])


def _line_comment_end(sql: str, start: int) -> int | None:
    """The index after the line break that ends the `--` comment at `start`; `None` if none."""
    # One search for either line break: two `str.find` calls would each scan to the end of
    # the text for a break it does not hold, once per comment (F-001).
    line_break = _LINE_BREAK.search(sql, start + 2)
    return line_break.end() if line_break else None


def _block_comment(sql: str, start: int) -> CommentSpan:
    depth = 1
    slash_free = True
    position = start + 2
    while depth:
        event = _BLOCK_EVENT.search(sql, position)
        if event is None:
            return CommentSpan(start, len(sql), closed=False, slash_free=False)
        text = event.group()
        if text == "/*":
            depth += 1
            slash_free = False
        elif text == "*/":
            depth -= 1
            if depth:
                slash_free = False
        else:
            slash_free = False
        position = event.end()
    return CommentSpan(start, position, closed=True, slash_free=slash_free)


def _quote_continues(sql: str, after: int) -> int | None:
    """`scan.l` `{quotecontinue}`: whitespace with a line break (and `--` comments that end
    with one), then `'`. The index after that `'`, or `None` when the string ends at `after`."""
    length = len(sql)
    position = after
    seen_newline = False
    while position < length:
        ch = sql[position]
        if ch in SQL_WHITESPACE:
            seen_newline = seen_newline or ch in _NEWLINES
            position += 1
        elif sql.startswith("--", position):
            end = _line_comment_end(sql, position)
            if end is None:
                return None
            seen_newline = True
            position = end
        else:
            return position + 1 if ch == "'" and seen_newline else None
    return None


def _escape_string_end(sql: str, quote: int) -> int | None:
    """The end of a string with backslash escapes (`E'…'`, or `'…'` when
    `standard_conforming_strings` is off) whose opening `'` is at `quote`; `None` if open."""
    length = len(sql)
    position = quote + 1
    while position < length:
        ch = sql[position]
        if ch == "\\":
            position += 2
        elif ch != "'":
            position += 1
        elif sql.startswith("'", position + 1):
            position += 2
        else:
            continued = _quote_continues(sql, position + 1)
            if continued is None:
                return position + 1
            position = continued
    return None


def _quoted_end(sql: str, start: int, quote: str) -> int | None:
    """The end of `'…'` or `"…"` at `start`, where a doubled quote stands for itself; `None`
    when it never closes."""
    position = start + 1
    while True:
        found = sql.find(quote, position)
        if found == -1:
            return None
        if sql.startswith(quote, found + 1):
            position = found + 2
        else:
            return found + 1


def _string_end(sql: str, quote: int, standard_conforming_strings: bool) -> int | None:
    prefix = sql[quote - 1] if quote else ""
    has_prefix = quote > 0 and _starts_token(sql, quote - 1)
    if prefix in "eE" and has_prefix:
        return _escape_string_end(sql, quote)
    if standard_conforming_strings or (prefix in "bBxX" and has_prefix):
        # Bit strings (`B'…'`, `X'…'`) never take backslash escapes.
        return _quoted_end(sql, quote, "'")
    return _escape_string_end(sql, quote)


def _token_end(sql: str, index: int, standard_conforming_strings: bool) -> int | None:
    """The end of the token at `index`, which is not whitespace, `;` or a comment; `None` for
    a quoted token that never closes."""
    ch = sql[index]
    if ch == "'":
        return _string_end(sql, index, standard_conforming_strings)
    if ch == '"':
        return _quoted_end(sql, index, '"')
    if ch == "$":
        tag = _DOLLAR_TAG.match(sql, index) if _starts_token(sql, index) else None
        if tag is None:
            return index + 1  # `$1`, or a `$` inside an identifier
        close = sql.find(tag.group(), tag.end())
        return None if close == -1 else close + len(tag.group())
    if ch in "/-":
        return index + 1
    match = _ORDINARY.match(sql, index)
    assert match is not None
    return match.end()


def scan_tail(sql: str, *, standard_conforming_strings: bool = True) -> TailInfo:
    """Scan `sql` once and describe what follows its last SQL token.

    `standard_conforming_strings` is the server setting: when it is off, a backslash escapes
    in every `'…'` string, not only in `E'…'`.
    """
    length = len(sql)
    run: list[CommentSpan] = []
    ends_in_line_comment = False
    ends_with_block = False
    position = 0
    while position < length:
        ch = sql[position]
        if ch in _TRAILING:
            blanks = _BLANKS.match(sql, position)
            assert blanks is not None
            position = blanks.end()
        elif sql.startswith("--", position):
            end = _line_comment_end(sql, position)
            ends_in_line_comment = end is None
            ends_with_block = False
            position = length if end is None else end
        elif sql.startswith("/*", position):
            span = _block_comment(sql, position)
            run.append(span)
            ends_with_block = True
            position = span.end
        else:
            if run:
                run = []
            ends_with_block = False
            end = _token_end(sql, position, standard_conforming_strings)
            if end is None:
                return TailInfo(run, False, False, ends_in_quote=True)
            position = end
    return TailInfo(run, ends_in_line_comment, ends_with_block, ends_in_quote=False)


def in_tail_window(sql: str, index: int) -> bool:
    """`sql[index]` lies inside `right(sql, 4096)`, the text that database readers scan."""
    return len(sql) - index <= TAIL_WINDOW


def has_marker(sql: str) -> bool:
    """`auditstream='` occurs in the last 8,192 characters: a cheap test, before any scan,
    of whether the statement may carry a tag near its end."""
    return sql.find(_MARKER, max(0, len(sql) - 2 * TAIL_WINDOW)) != -1


def may_end_in_quote(sql: str) -> bool:
    """A cheap test, before any scan: `False` means the text holds no `'`, `"` or `$`, so it
    cannot end inside a string, quoted identifier or dollar quote."""
    return "'" in sql or '"' in sql or "$" in sql


def may_end_with_run(sql: str) -> bool:
    """A cheap test, before any scan, of whether a comment can follow the last SQL token.

    Without trailing whitespace and `;`, a run whose last element is a block comment ends with
    `*/`, and one whose last element is a `--` comment has `--` on its last line. `False` means
    that no comment follows the last token and the text does not end inside a `--` comment.
    """
    stripped = sql.rstrip(_TRAILING)
    if len(stripped) >= 4 and stripped.endswith("*/"):
        return True
    dash = stripped.rfind("--")
    if dash == -1:
        return False
    return not any(newline in stripped[dash:] for newline in _NEWLINES)
