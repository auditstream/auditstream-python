"""The `## psycopg 3` snippet of the README runs as written (audit finding S-035): every name it
loads is imported or assigned in the snippet, a builtin, or `dsn`, the connection string the line
before the snippet names."""

from __future__ import annotations

import ast
import builtins
import contextlib
import io
import tokenize
from pathlib import Path

README = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")


def section(title: str) -> str:
    return README.split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0]


def python_block(text: str) -> str:
    return text.split("```python\n", 1)[1].split("\n```", 1)[0]


def comment_expressions(source: str) -> list[ast.AST]:
    """The comments that are code, such as `# or instrument(psycopg.connect(dsn))`: a reader
    runs them as the alternative they offer, so their names must be defined too."""
    found: list[ast.AST] = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            text = token.string.lstrip("#").strip().removeprefix("or ")
            with contextlib.suppress(SyntaxError):
                found.append(ast.parse(text, mode="eval"))
    return found


def undefined_names(source: str, given: set[str]) -> list[str]:
    trees = [ast.parse(source), *comment_expressions(source)]
    nodes = [node for tree in trees for node in ast.walk(tree)]
    defined = set(given) | set(dir(builtins))
    for node in nodes:
        if isinstance(node, ast.Import | ast.ImportFrom):
            defined.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            defined.add(node.id)
    loaded = {n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    return sorted(loaded - defined)


def test_the_check_reports_a_name_used_without_import() -> None:
    source = "import a\nb = a.c(dsn, d)  # or e.f(dsn)\nprint(b)  # prints b\n"
    assert undefined_names(source, {"dsn"}) == ["d", "e"]


def test_the_psycopg3_snippet_defines_every_name_it_uses() -> None:
    assert undefined_names(python_block(section("psycopg 3")), {"dsn"}) == []


def test_the_psycopg3_snippet_says_what_dsn_is_and_that_pools_need_psycopg_pool() -> None:
    before = " ".join(section("psycopg 3").split("```python", 1)[0].split())
    assert "`dsn`" in before
    assert "connection string" in before
    assert "`psycopg-pool`" in before
