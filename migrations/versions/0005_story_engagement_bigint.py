"""allow story engagement to exceed one item-sized integer

Revision ID: 0005_engagement_bigint
Revises: 0004_seed_topics
Create Date: 2026-08-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_engagement_bigint"
down_revision: str | None = "0004_seed_topics"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for table in ("stories", "trend_snapshots"):
        op.alter_column(
            table,
            "engagement",
            existing_type=sa.Integer(),
            type_=sa.BigInteger(),
            existing_nullable=False,
        )


def downgrade() -> None:
    for table in ("trend_snapshots", "stories"):
        op.alter_column(
            table,
            "engagement",
            existing_type=sa.BigInteger(),
            type_=sa.Integer(),
            existing_nullable=False,
            postgresql_using="engagement::integer",
        )
