"""The ORM mapping of the integration table `note` (`tests/support/db.py`), shared by the
SQLAlchemy tests so that one mapping of it exists."""

from __future__ import annotations

from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Note(Base):
    __tablename__ = "note"

    id: Mapped[int] = mapped_column(primary_key=True)
    run: Mapped[str | None]
    writer: Mapped[str | None]
    body: Mapped[str | None]


note = Note.__table__
