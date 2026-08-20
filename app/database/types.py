"""Reusable column types."""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy import Enum


def enum_column[T: StrEnum](enum_class: type[T], *, length: int = 20) -> Enum:
    """Map a ``StrEnum`` to a ``VARCHAR`` + ``CHECK`` column holding its *values*.

    Three things this fixes over a bare ``Enum(SomeEnum)``:

    * SQLAlchemy persists member *names* by default, so ``SourceKind.SOCIAL``
      would be stored as ``"SOCIAL"`` while the API returns ``"social"``.
      ``values_callable`` makes the database agree with the wire format.
    * ``native_enum=False`` avoids a PostgreSQL ``ENUM`` type, whose
      ``ALTER TYPE ... ADD VALUE`` cannot run inside a transaction and so does
      not fit a normal migration.
    * ``create_constraint`` defaults to ``False``, which would leave a plain
      ``VARCHAR`` accepting anything. Only ``validate_strings`` would guard it,
      and that lives in Python -- bypassed by every bulk insert, COPY and data
      migration, which is exactly how the ingest path writes.
    """
    return Enum(
        enum_class,
        native_enum=False,
        create_constraint=True,
        length=length,
        validate_strings=True,
        values_callable=lambda enum: [member.value for member in enum],
    )
