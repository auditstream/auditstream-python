"""Auditstream with Flask: every request writes with its own actor.

`create_app()` is a small order service on Flask-SQLAlchemy. The `Auditstream` extension resolves
the actor of each request from its bearer token, opens the scope for the request and closes it
when the response ends; `required=True` answers 401 to a request without an actor.

Serve it with `flask --app app run`, or run `python app.py` (see README.md): it sends a few
requests through Flask's test client, then prints the order's history.
"""

from __future__ import annotations

import json
import os
from decimal import Decimal
from typing import Any

from flask import Flask, Request, request
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import Numeric, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Mapped, mapped_column

from auditstream import Context, safe_request_id
from auditstream.flask import Auditstream

db = SQLAlchemy()

# A stand-in for real authentication: bearer tokens and the actor each one is.
TOKENS: dict[str, dict[str, object]] = {
    "alice-token": {"type": "user", "id": "usr_alice"},
    "bob-token": {"type": "user", "id": "usr_bob"},
    "billing-token": {
        "type": "ai_agent",
        "id": "agt_billing",
        "onBehalfOf": {"type": "user", "id": "usr_alice"},
    },
}


class Order(db.Model):  # type: ignore[name-defined,misc]
    __tablename__ = "shop_order"

    id: Mapped[int] = mapped_column(primary_key=True)
    customer: Mapped[str]
    status: Mapped[str]
    total: Mapped[Decimal] = mapped_column(Numeric(10, 2))


def request_actor(req: Request) -> dict[str, object] | None:
    """The actor of the request's bearer token, or `None` (then `required` answers 401)."""
    scheme, _, token = req.headers.get("Authorization", "").partition(" ")
    return TOKENS.get(token) if scheme == "Bearer" else None


def request_context(req: Request) -> Context:
    """A client-supplied request ID is recorded only when it is safe."""
    return Context(request_id=safe_request_id(req.headers.get("X-Request-Id")), source="api")


def create_app() -> Flask:
    url = make_url(os.environ["DATABASE_URL"])
    if url.drivername == "postgresql":  # no driver named: psycopg 3
        url = url.set(drivername="postgresql+psycopg")
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = url
    db.init_app(app)
    # After db.init_app: sqlalchemy=db instruments the engines it made.
    ext = Auditstream(
        app, actor=request_actor, context=request_context, required=True, sqlalchemy=db
    )

    @app.get("/health")
    @ext.exempt  # below the route decorator
    def health() -> str:
        return "ok"

    @app.post("/orders")
    def create_order() -> tuple[dict[str, Any], int]:
        body = request.get_json()
        order = Order(customer=body["customer"], status="draft", total=Decimal(body["total"]))
        db.session.add(order)
        db.session.commit()  # flushed inside the request, so under its scope
        return {"id": order.id}, 201

    @app.post("/orders/<int:order_id>/<status>")
    def set_status(order_id: int, status: str) -> dict[str, Any]:
        order = db.get_or_404(Order, order_id)
        order.status = status
        db.session.commit()
        return {"id": order.id, "status": order.status}

    @app.get("/orders/<int:order_id>/history")
    def history(order_id: int) -> list[Any]:
        # Needs an access check in a real application: this returns every writer's actor,
        # onBehalfOf included, to any caller with a token. Authorize the caller for the order
        # (its owner, an auditor role) before reading auditstream.changes.
        rows = db.session.execute(
            text(
                "SELECT op, actor_source, actor FROM auditstream.changes"
                " WHERE table_name = 'shop_order' AND record_id ->> 'id' = :id ORDER BY id"
            ),
            {"id": str(order_id)},
        )
        return [list(row) for row in rows]

    return app


def main() -> None:
    client = create_app().test_client()

    def auth(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}", "X-Request-Id": f"req_{token}"}

    created = client.post("/orders", json={"customer": "ACME", "total": "120.00"})
    print(f"without a token: {created.status_code}")
    print(f"health: {client.get('/health').status_code}")
    created = client.post(
        "/orders", json={"customer": "ACME", "total": "120.00"}, headers=auth("alice-token")
    )
    order_id = created.get_json()["id"]
    client.post(f"/orders/{order_id}/review", headers=auth("bob-token"))
    client.post(f"/orders/{order_id}/paid", headers=auth("billing-token"))
    print(f"order {order_id}")
    for op, source, actor in client.get(
        f"/orders/{order_id}/history", headers=auth("alice-token")
    ).get_json():
        print(f"{op:<6} {source or '-':<7} {json.dumps(actor, sort_keys=True)}")


if __name__ == "__main__":
    main()
