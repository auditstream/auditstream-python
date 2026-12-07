"""The trailing comment transport of `spec/transport.md`.

`encode` gives the unpadded base64url value of the `auditstream` key. The statement functions
(`tag_sql`, `retag_sql`, `outgoing`, `decode_sql`, `is_tagged`) build on it.
"""

from __future__ import annotations

from auditstream._model import Actor, Context, Scope

__all__ = ["encode"]


def encode(actor: Actor, context: Context | None = None) -> str:
    """The unpadded base64url of the canonical JSON of `actor` and `context`
    ("Canonical JSON and base64url encoding"). Raises `InvalidActorError`,
    `InvalidContextError` or `PayloadTooLargeError`."""
    return Scope.build(actor, context).encoded
