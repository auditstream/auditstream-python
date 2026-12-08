"""The Flask-Migrate application of `tests/integration/test_flask_migrate.py`.

The test copies this file into a temporary project as `app.py` and runs `flask --app
'app:create_app()' db ...` there, so the `migrations/` directory is the project's own. The same
module, imported from the tests, serves the request that writes.

`Invoice` is the model that `flask db migrate` turns into revision `0001`. The extension is set
up as an application would: `db.init_app`, then `Migrate`, then `Auditstream(..., sqlalchemy=db)`,
so the `flask db` commands run with instrumented engines, outside any request and scope.

Environment: `MIGRATE_APP_DATABASE_URL`, an SQLAlchemy URL.
"""

from __future__ import annotations

import os
from typing import Any

from flask import Flask
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import BigInteger, Text
from sqlalchemy.orm import Mapped, mapped_column

from auditstream.flask import Auditstream

ACTOR = "X-Test-Actor"

db = SQLAlchemy()


class Invoice(db.Model):  # type: ignore[name-defined,misc]
    __tablename__ = "invoice"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    number: Mapped[str] = mapped_column(Text)


def header_actor(req: Any) -> dict[str, str] | None:
    writer = req.headers.get(ACTOR)
    return None if writer is None else {"type": "user", "id": writer}


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = os.environ["MIGRATE_APP_DATABASE_URL"]
    db.init_app(app)
    Migrate(app, db)
    Auditstream(app, actor=header_actor, sqlalchemy=db)

    @app.post("/invoices/<number>")
    def create(number: str) -> tuple[str, int]:
        db.session.add(Invoice(number=number))
        db.session.commit()
        return "created", 201

    return app
