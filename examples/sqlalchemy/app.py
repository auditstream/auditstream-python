"""Auditstream with SQLAlchemy: who changed an order, recorded by PostgreSQL.

Run with `DATABASE_URL` set (see README.md). It writes one order as four actors, through the
ORM, a savepoint and Core, then prints the order's history from `auditstream.changes`.
"""

from __future__ import annotations

import json
import os
from decimal import Decimal

from sqlalchemy import Engine, Numeric, create_engine, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from auditstream import Actor, Principal, audit
from auditstream.sqlalchemy import instrument_engine


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "shop_order"

    id: Mapped[int] = mapped_column(primary_key=True)
    customer: Mapped[str]
    status: Mapped[str]
    total: Mapped[Decimal] = mapped_column(Numeric(10, 2))


def make_engine() -> Engine:
    """An audited engine on `DATABASE_URL`; psycopg 3 when the URL names no driver."""
    url = make_url(os.environ["DATABASE_URL"])
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    return instrument_engine(create_engine(url))


def main() -> None:
    engine = make_engine()
    alice = {"type": "user", "id": "usr_alice"}

    # ORM: the actor is read when the session flushes, so commit inside the scope.
    # `session.begin()` commits as it exits, before the scope does.
    with Session(engine) as session:
        with audit.scope(alice, context={"requestId": "req_1"}), session.begin():
            order = Order(customer="ACME", status="draft", total=Decimal("120.00"))
            session.add(order)

        # A transaction with a savepoint: every statement carries the scope's actor.
        with audit.scope({"type": "user", "id": "usr_bob"}), session.begin():
            order.status = "review"
            with session.begin_nested():
                order.total = Decimal("99.00")
        order_id = order.id

    # Core, as an agent acting for alice.
    agent = Actor("ai_agent", "agt_billing", on_behalf_of=Principal("user", "usr_alice"))
    with audit.scope(agent), engine.begin() as conn:
        conn.execute(update(Order).where(Order.id == order_id).values(status="paid"))

    # Outside any scope, nothing is attributed: the actor is recorded as NULL.
    with engine.begin() as conn:
        conn.execute(update(Order).where(Order.id == order_id).values(status="archived"))

    with engine.connect() as conn:
        history = conn.execute(
            text(
                "SELECT op, actor, actor_source FROM auditstream.changes"
                " WHERE table_name = 'shop_order' AND record_id ->> 'id' = :id ORDER BY id"
            ),
            {"id": str(order_id)},
        )
        print(f"order {order_id}")
        for op, actor, source in history:
            who = json.dumps(actor, sort_keys=True) if actor is not None else "NULL"
            print(f"{op:<6} {source or '-':<7} {who}")
    engine.dispose()


if __name__ == "__main__":
    main()
