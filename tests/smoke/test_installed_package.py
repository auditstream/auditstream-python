"""Smoke tests of the installed wheel: the core API, and the import of the Flask extension from
its extra, with no database.

The gate and CI copy this directory out of the source tree and run it with the Python of a clean
virtual environment where only the built wheel is installed, so `auditstream` can only come from
that wheel. Nothing here imports the repository's test helpers. Expected texts are written out
from `spec/transport.md` 0.2.x, not computed with the SDK.

A plain `pytest` does not collect this directory (`testpaths` in pyproject.toml): from the source
tree, with the editable install, the installed-wheel checks fail by design. To run it by hand:

    uv build --wheel --out-dir dist && uv venv /tmp/w
    uv pip install --python /tmp/w/bin/python dist/*.whl pytest
    cp -r tests/smoke /tmp/smoke_tests
    cd /tmp && PYTHONSAFEPATH=1 /tmp/w/bin/python -m pytest smoke_tests
"""

import importlib.metadata
import subprocess
import sys
from pathlib import Path

import pytest

import auditstream
from auditstream import (
    Actor,
    AuditstreamError,
    InvalidActorError,
    InvalidContextError,
    NoActiveScopeError,
    PayloadTooLargeError,
    Principal,
    Scope,
    UnsupportedDriverError,
    UnsupportedQueryError,
    audit,
)
from auditstream.transport import decode_sql, encode, outgoing, retag_sql, tag_sql

STATEMENT = "UPDATE invoice SET status = $1 WHERE id = $2"

# Worked example 1 (spec/transport.md, "Worked examples"). The spec says 30 bytes and 40
# characters; its texts are 29 and 39 (ceil(29 * 4 / 3) = 39), which is what this checks. A spec
# erratum, to be reported on auditstream/auditstream by a maintainer (this run calls no GitHub).
USER_JSON = '{"type":"user","id":"usr_42"}'
USER_TAG = "eyJ0eXBlIjoidXNlciIsImlkIjoidXNyXzQyIn0"

# Worked example 2.
AGENT_JSON = (
    '{"type":"ai_agent","id":"billing-agent","onBehalfOf":{"type":"user","id":"usr_42"},'
    '"tenant":"org_acme"}'
)
AGENT_TAG = (
    "eyJ0eXBlIjoiYWlfYWdlbnQiLCJpZCI6ImJpbGxpbmctYWdlbnQiLCJvbkJlaGFsZk9mIjp7InR5cGUiOiJ1c2VyIiwi"
    "aWQiOiJ1c3JfNDIifSwidGVuYW50Ijoib3JnX2FjbWUifQ"
)
TRACEPARENT = "traceparent='00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01'"

# Another actor's tag: {"type":"user","id":"usr_7"}.
USR_7_TAG = "eyJ0eXBlIjoidXNlciIsImlkIjoidXNyXzcifQ"


def test_the_package_is_the_installed_wheel_with_its_version() -> None:
    dist = importlib.metadata.distribution("auditstream-sdk")
    assert auditstream.__version__ == dist.version
    # The module imported is the one the wheel installed, not a source tree on the path.
    module_dir = Path(auditstream.__file__).resolve().parent
    assert Path(str(dist.locate_file("auditstream/__init__.py"))).resolve().parent == module_dir


def test_py_typed_is_installed() -> None:
    files = importlib.metadata.files("auditstream-sdk") or []
    assert "auditstream/py.typed" in {f.as_posix() for f in files}
    assert (Path(auditstream.__file__).parent / "py.typed").is_file()


# Records every attempt to import a driver, even one guarded by `except ImportError`, which a
# check of sys.modules in a venv without the driver would miss.
NO_DRIVER = """
import sys
tried = []
class Finder:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {"flask", "psycopg", "psycopg2", "psycopg_pool", "sqlalchemy"}:
            tried.append(name)
        return None
sys.meta_path.insert(0, Finder())
import auditstream, auditstream.errors, auditstream.transport
print(",".join(tried))
"""


def test_the_core_never_tries_to_import_a_driver() -> None:
    result = subprocess.run(
        [sys.executable, "-c", NO_DRIVER], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == ""


def test_the_flask_extension_comes_from_the_wheel_with_its_extra() -> None:
    """The gate installs the wheel with its extras; Flask comes from the `flask` extra."""
    requires = importlib.metadata.requires("auditstream-sdk") or []
    assert any(
        r.startswith("flask") and "extra == 'flask'" in r.replace('"', "'") for r in requires
    ), requires
    import auditstream.flask  # noqa: PLC0415

    module = Path(auditstream.flask.__file__).resolve()
    assert module.parent == Path(auditstream.__file__).resolve().parent
    assert issubclass(auditstream.flask.ActorRequiredError, InvalidActorError)


def test_every_public_name_is_importable() -> None:
    for name in auditstream.__all__:
        assert getattr(auditstream, name) is not None, name


def test_worked_example_1_minimal_user_actor() -> None:
    actor = Actor.user("usr_42")
    scope = Scope.build(actor)
    assert scope.json == USER_JSON
    assert len(USER_JSON.encode()) == 29
    assert encode(actor) == USER_TAG
    assert len(USER_TAG) == 39
    tagged = f"{STATEMENT} /*auditstream='{USER_TAG}'*/"
    assert tag_sql(STATEMENT, scope) == tagged
    with audit.scope({"type": "user", "id": "usr_42"}):
        assert tag_sql(STATEMENT) == tagged
    assert tag_sql(STATEMENT) == STATEMENT  # no scope, no tag
    assert decode_sql(tagged).actor == {"type": "user", "id": "usr_42"}


def test_worked_example_2_ai_agent_with_traceparent() -> None:
    actor = Actor.ai_agent(
        "billing-agent", on_behalf_of=Principal(type="user", id="usr_42"), tenant="org_acme"
    )
    assert Scope.build(actor).json == AGENT_JSON
    assert len(AGENT_JSON.encode()) == 103
    assert encode(actor) == AGENT_TAG
    assert len(AGENT_TAG) == 138
    sql = f"{STATEMENT} /*{TRACEPARENT},auditstream='{AGENT_TAG}'*/"
    decoded = decode_sql(sql)
    assert decoded.actor == {
        "type": "ai_agent",
        "id": "billing-agent",
        "onBehalfOf": {"type": "user", "id": "usr_42"},
        "tenant": "org_acme",
    }
    assert decoded.actor_source == "comment"
    # Already the scope's tag: sent as it is, and never prepared.
    assert outgoing(sql, Scope.build(actor)) == (sql, False)


def test_retag_replaces_a_tag_for_another_actor() -> None:
    # Conformance case active-scope/tag-for-another-actor-is-replaced.
    sql = f"{STATEMENT} /*auditstream='{USR_7_TAG}'*/"
    scope = Scope.build({"type": "user", "id": "usr_42"})
    assert retag_sql(sql, scope) == f"{STATEMENT} /*auditstream='{USER_TAG}'*/"
    # Outside a scope the existing tag is kept, and the statement is not prepared.
    assert outgoing(sql, None) == (sql, False)
    assert outgoing(STATEMENT, None) == (STATEMENT, True)


def test_an_integral_float_in_extra_is_written_as_an_integer() -> None:
    scope = Scope.build(Actor.user("usr_42", extra={"plan": 2.0}))
    assert scope.json == '{"type":"user","id":"usr_42","plan":2}'


def test_error_classes() -> None:
    expected = {
        InvalidActorError: ("INVALID_ACTOR", ValueError),
        InvalidContextError: ("INVALID_CONTEXT", ValueError),
        PayloadTooLargeError: ("PAYLOAD_TOO_LARGE", ValueError),
        NoActiveScopeError: ("NO_ACTIVE_SCOPE", LookupError),
        UnsupportedQueryError: ("UNSUPPORTED_QUERY", TypeError),
        UnsupportedDriverError: ("UNSUPPORTED_DRIVER", TypeError),
    }
    for error, (code, builtin) in expected.items():
        assert issubclass(error, AuditstreamError)
        assert issubclass(error, builtin)
        assert error.code == code
        assert getattr(auditstream.errors, error.__name__) is error


def test_errors_are_raised() -> None:
    with pytest.raises(InvalidActorError):
        Scope.build({"type": "robot", "id": "r1"})
    with pytest.raises(InvalidContextError):
        Scope.build({"type": "user", "id": "usr_42"}, {"requestId": ""})
    with pytest.raises(PayloadTooLargeError):
        encode(Actor.user("usr_42", extra={"note": "x" * 600}))
    with pytest.raises(NoActiveScopeError):
        audit.set_config_value()
