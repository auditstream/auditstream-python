"""The `## psycopg 3` snippet of the README runs as written (audit finding S-035): every name it
loads is imported or assigned in the snippet, a builtin, or `dsn`, the connection string the line
before the snippet names. The example READMEs run the app as an application role (S-066)."""

from __future__ import annotations

import ast
import builtins
import contextlib
import io
import re
import tokenize
from pathlib import Path
from urllib.parse import urlsplit

import pytest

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


EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def example_roles(readme: str) -> tuple[list[str], list[str]]:
    """The users of the `DATABASE_URL`s a README's commands export, in order, and the roles its
    commands give to `--app-role`."""
    commands = "\n".join(re.findall(r"```sh\n(.*?)```", readme, re.S))
    urls = re.findall(r'export DATABASE_URL="([^"]+)"', commands)
    users = [urlsplit(url).username or "" for url in urls]
    return users, re.findall(r"--app-role\s+([\w$]+)", commands)


def test_the_check_reads_the_users_and_the_app_role() -> None:
    readme = (
        "Step 1, with `--app-role other` in the text:\n```sh\n"
        'export DATABASE_URL="postgresql://postgres@localhost/shop"\n'
        "auditstream init --table public.t --app-role app_user\n```\n"
        'Step 2:\n```sh\nexport DATABASE_URL="postgresql://app_user@localhost/shop"\n```\n'
    )
    assert example_roles(readme) == (["postgres", "app_user"], ["app_user"])


@pytest.mark.parametrize("example", ["sqlalchemy", "flask"])
def test_the_examples_run_the_app_as_another_role(example: str) -> None:
    """Audit finding S-066: step 1 installs capture as a role that may (the `postgres`
    superuser), step 2 runs `app.py` as the application role given to `--app-role`, not as that
    superuser (spec/transport.md, "Trust model": the recorded actor is worth the trust placed in
    the role that sent the statement). The role is created in step 1 and `schema.sql` grants it
    what the app needs."""
    readme = (EXAMPLES / example / "README.md").read_text(encoding="utf-8")
    users, app_roles = example_roles(readme)
    assert len(users) == 2, users
    install, app = users
    assert app != install
    assert app_roles == [app]
    step_1 = readme.split("\n2. ", 1)[0]
    assert re.search(rf"CREATE ROLE {app} LOGIN\b", step_1), "step 1 creates the role"
    assert "SUPERUSER" not in step_1
    schema = (EXAMPLES / example / "schema.sql").read_text(encoding="utf-8")
    assert re.search(rf"GRANT [^;]+ ON public\.shop_order TO {app};", schema)
    assert re.search(rf"GRANT USAGE ON SEQUENCE public\.shop_order_id_seq TO {app};", schema)
