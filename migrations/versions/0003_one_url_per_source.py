"""one normalized item per source per canonical URL

``FOR UPDATE SKIP LOCKED`` stops two workers normalizing the same raw row, but
it does nothing for deduplication: worker A's insert is invisible to worker
B's lookup until A commits, so both create a normalized row for the same
publication. The application now serializes that stage with an advisory lock;
this index is the guarantee that survives a bug in it.

Only the URL half can be a constraint. Identical *headlines* from one source
are legitimate -- LWN publishes "Security updates for Tuesday" every week --
so that half stays a windowed application check.

Revision ID: 0003_one_url_per_source
Revises: 0002_seed_sources
Create Date: 2026-08-20
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003_one_url_per_source"
down_revision: str | None = "0002_seed_sources"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "uq_normalized_items_source_id_url_hash"


def upgrade() -> None:
    op.create_index(
        INDEX_NAME,
        "normalized_items",
        ["source_id", "url_hash"],
        unique=True,
        postgresql_where="url_hash IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="normalized_items")
