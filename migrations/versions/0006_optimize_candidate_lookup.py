"""optimize normalized item candidate lookup

Revision ID: 0006_candidate_lookup
Revises: 0005_engagement_bigint
Create Date: 2026-08-20
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0006_candidate_lookup"
down_revision: str | None = "0005_engagement_bigint"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # btree_gin is a trusted PostgreSQL extension. It gives scalar timestamp
    # columns a GIN operator class without granting the application superuser.
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gin")
    op.drop_index("ix_normalized_items_title_tokens", table_name="normalized_items")
    op.create_index(
        "ix_normalized_items_tokens_published_gin",
        "normalized_items",
        ["title_tokens", "published_at"],
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_normalized_items_tokens_published_gin",
        table_name="normalized_items",
        postgresql_using="gin",
    )
    op.create_index(
        "ix_normalized_items_title_tokens",
        "normalized_items",
        ["title_tokens"],
        postgresql_using="gin",
    )
