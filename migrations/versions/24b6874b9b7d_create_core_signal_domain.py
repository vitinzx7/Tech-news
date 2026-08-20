"""create core signal domain

Baseline schema: sources, the raw/normalized item pair, stories, topics and
trend snapshots.

Revision ID: 24b6874b9b7d
Revises: 
Create Date: 2026-08-19 23:13:53.726299
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '24b6874b9b7d'
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('sources',
    sa.Column('slug', sa.String(length=80), nullable=False),
    sa.Column('name', sa.String(length=160), nullable=False),
    sa.Column('kind', sa.Enum('social', 'development', 'news', 'official', 'research', 'security', name='sourcekind', native_enum=False, create_constraint=True, length=20), nullable=False),
    sa.Column('collector', sa.String(length=40), nullable=False),
    sa.Column('config', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('weight', sa.Float(), server_default='1.0', nullable=False),
    sa.Column('enabled', sa.Boolean(), server_default='true', nullable=False),
    sa.Column('poll_interval_seconds', sa.Integer(), server_default='900', nullable=False),
    sa.Column('last_polled_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('poll_interval_seconds >= 30', name=op.f('ck_sources_poll_interval_min')),
    sa.CheckConstraint('weight > 0 AND weight <= 5', name=op.f('ck_sources_weight_in_range')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sources')),
    sa.UniqueConstraint('slug', name=op.f('uq_sources_slug'))
    )
    op.create_table('stories',
    sa.Column('title', sa.String(length=500), nullable=False),
    sa.Column('summary', sa.Text(), nullable=True),
    sa.Column('title_tokens', postgresql.ARRAY(sa.String(length=64)), server_default='{}', nullable=False),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_activity_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('items_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('sources_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('engagement', sa.Integer(), server_default='0', nullable=False),
    sa.Column('trend_score', sa.Float(), server_default='0', nullable=False),
    sa.Column('rising_score', sa.Float(), server_default='0', nullable=False),
    sa.Column('status', sa.Enum('new', 'rising', 'trending', 'stable', 'cooling', name='storystatus', native_enum=False, create_constraint=True, length=20), server_default='new', nullable=False),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('array_length(title_tokens, 1) IS NULL OR array_length(title_tokens, 1) <= 32', name=op.f('ck_stories_title_tokens_bounded')),
    sa.CheckConstraint('items_count >= 0 AND sources_count >= 0 AND engagement >= 0', name=op.f('ck_stories_counters_non_negative')),
    sa.CheckConstraint('last_activity_at >= first_seen_at', name=op.f('ck_stories_activity_after_first_seen')),
    sa.CheckConstraint('rising_score >= 0 AND rising_score <= 100', name=op.f('ck_stories_rising_score_range')),
    sa.CheckConstraint('trend_score >= 0 AND trend_score <= 100', name=op.f('ck_stories_trend_score_range')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_stories'))
    )
    op.create_index(op.f('ix_stories_last_activity_at'), 'stories', ['last_activity_at'], unique=False)
    op.create_index('ix_stories_rising_ranking', 'stories', ['status', 'rising_score', 'id'], unique=False)
    op.create_index('ix_stories_rising_score_id', 'stories', ['rising_score', 'id'], unique=False)
    op.create_index('ix_stories_title_tokens', 'stories', ['title_tokens'], unique=False, postgresql_using='gin')
    op.create_index('ix_stories_trend_ranking', 'stories', ['status', 'trend_score', 'id'], unique=False)
    op.create_index('ix_stories_trend_score_id', 'stories', ['trend_score', 'id'], unique=False)
    op.create_table('topics',
    sa.Column('slug', sa.String(length=60), nullable=False),
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_topics')),
    sa.UniqueConstraint('slug', name=op.f('uq_topics_slug'))
    )
    op.create_table('raw_items',
    sa.Column('source_id', sa.UUID(), nullable=False),
    sa.Column('external_id', sa.String(length=200), nullable=False),
    sa.Column('item_type', sa.Enum('article', 'post', 'discussion', 'release', 'repository', name='itemtype', native_enum=False, create_constraint=True, length=20), nullable=False),
    sa.Column('title', sa.String(length=500), nullable=True),
    sa.Column('content', sa.String(length=20000), nullable=True),
    sa.Column('author', sa.String(length=200), nullable=True),
    sa.Column('url', sa.String(length=2048), nullable=True),
    sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('collected_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('normalized_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('raw_metadata', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("url IS NULL OR url ~ '^https?://'", name=op.f('ck_raw_items_url_is_http')),
    sa.ForeignKeyConstraint(['source_id'], ['sources.id'], name=op.f('fk_raw_items_source_id_sources'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_raw_items')),
    sa.UniqueConstraint('source_id', 'external_id', name=op.f('uq_raw_items_source_id_external_id'))
    )
    op.create_index('ix_raw_items_pending_normalization', 'raw_items', ['collected_at'], unique=False, postgresql_where=sa.text('normalized_at IS NULL'))
    op.create_index('ix_raw_items_source_id_collected_at', 'raw_items', ['source_id', 'collected_at'], unique=False)
    op.create_table('story_topics',
    sa.Column('story_id', sa.UUID(), nullable=False),
    sa.Column('topic_id', sa.UUID(), nullable=False),
    sa.Column('confidence', sa.Float(), server_default='1.0', nullable=False),
    sa.CheckConstraint('confidence >= 0 AND confidence <= 1', name=op.f('ck_story_topics_confidence_range')),
    sa.ForeignKeyConstraint(['story_id'], ['stories.id'], name=op.f('fk_story_topics_story_id_stories'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['topic_id'], ['topics.id'], name=op.f('fk_story_topics_topic_id_topics'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('story_id', 'topic_id', name=op.f('pk_story_topics'))
    )
    op.create_index(op.f('ix_story_topics_topic_id'), 'story_topics', ['topic_id'], unique=False)
    op.create_table('trend_snapshots',
    sa.Column('story_id', sa.UUID(), nullable=False),
    sa.Column('score', sa.Float(), nullable=False),
    sa.Column('rising_score', sa.Float(), nullable=False),
    sa.Column('sources_count', sa.Integer(), nullable=False),
    sa.Column('items_count', sa.Integer(), nullable=False),
    sa.Column('engagement', sa.Integer(), nullable=False),
    sa.Column('calculated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.CheckConstraint('rising_score >= 0 AND rising_score <= 100', name=op.f('ck_trend_snapshots_rising_score_range')),
    sa.CheckConstraint('score >= 0 AND score <= 100', name=op.f('ck_trend_snapshots_score_range')),
    sa.CheckConstraint('sources_count >= 0 AND items_count >= 0 AND engagement >= 0', name=op.f('ck_trend_snapshots_counters_non_negative')),
    sa.ForeignKeyConstraint(['story_id'], ['stories.id'], name=op.f('fk_trend_snapshots_story_id_stories'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_trend_snapshots')),
    sa.UniqueConstraint('story_id', 'calculated_at', name=op.f('uq_trend_snapshots_story_id_calculated_at'))
    )
    op.create_table('normalized_items',
    sa.Column('raw_item_id', sa.UUID(), nullable=False),
    sa.Column('source_id', sa.UUID(), nullable=False),
    sa.Column('story_id', sa.UUID(), nullable=True),
    sa.Column('item_type', sa.Enum('article', 'post', 'discussion', 'release', 'repository', name='itemtype', native_enum=False, create_constraint=True, length=20), nullable=False),
    sa.Column('title', sa.String(length=500), nullable=False),
    sa.Column('title_fingerprint', sa.String(length=500), nullable=False),
    sa.Column('title_tokens', postgresql.ARRAY(sa.String(length=64)), server_default='{}', nullable=False),
    sa.Column('content', sa.String(length=20000), nullable=True),
    sa.Column('author', sa.String(length=200), nullable=True),
    sa.Column('url', sa.String(length=2048), nullable=True),
    sa.Column('url_hash', sa.String(length=64), nullable=True),
    sa.Column('domain', sa.String(length=253), nullable=True),
    sa.Column('published_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('likes', sa.Integer(), nullable=True),
    sa.Column('comments', sa.Integer(), nullable=True),
    sa.Column('shares', sa.Integer(), nullable=True),
    sa.Column('score', sa.Integer(), nullable=True),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("url IS NULL OR url ~ '^https?://'", name=op.f('ck_normalized_items_url_is_http')),
    sa.CheckConstraint('array_length(title_tokens, 1) IS NULL OR array_length(title_tokens, 1) <= 32', name=op.f('ck_normalized_items_title_tokens_bounded')),
    sa.CheckConstraint('likes >= 0 AND comments >= 0 AND shares >= 0 AND score >= 0', name=op.f('ck_normalized_items_metrics_non_negative')),
    sa.ForeignKeyConstraint(['raw_item_id'], ['raw_items.id'], name=op.f('fk_normalized_items_raw_item_id_raw_items'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['source_id'], ['sources.id'], name=op.f('fk_normalized_items_source_id_sources'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['story_id'], ['stories.id'], name=op.f('fk_normalized_items_story_id_stories'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_normalized_items')),
    sa.UniqueConstraint('raw_item_id', name=op.f('uq_normalized_items_raw_item_id'))
    )
    op.create_index('ix_normalized_items_domain_published_at', 'normalized_items', ['domain', 'published_at'], unique=False)
    op.create_index('ix_normalized_items_fingerprint_published', 'normalized_items', ['title_fingerprint', 'published_at'], unique=False)
    op.create_index(op.f('ix_normalized_items_published_at'), 'normalized_items', ['published_at'], unique=False)
    op.create_index('ix_normalized_items_source_id_published_at', 'normalized_items', ['source_id', 'published_at'], unique=False)
    op.create_index('ix_normalized_items_story_id_published_at', 'normalized_items', ['story_id', 'published_at'], unique=False)
    op.create_index('ix_normalized_items_title_tokens', 'normalized_items', ['title_tokens'], unique=False, postgresql_using='gin')
    op.create_index('ix_normalized_items_url_hash_published', 'normalized_items', ['url_hash', 'published_at'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_normalized_items_url_hash_published', table_name='normalized_items')
    op.drop_index('ix_normalized_items_title_tokens', table_name='normalized_items', postgresql_using='gin')
    op.drop_index('ix_normalized_items_story_id_published_at', table_name='normalized_items')
    op.drop_index('ix_normalized_items_source_id_published_at', table_name='normalized_items')
    op.drop_index(op.f('ix_normalized_items_published_at'), table_name='normalized_items')
    op.drop_index('ix_normalized_items_fingerprint_published', table_name='normalized_items')
    op.drop_index('ix_normalized_items_domain_published_at', table_name='normalized_items')
    op.drop_table('normalized_items')
    op.drop_table('trend_snapshots')
    op.drop_index(op.f('ix_story_topics_topic_id'), table_name='story_topics')
    op.drop_table('story_topics')
    op.drop_index('ix_raw_items_source_id_collected_at', table_name='raw_items')
    op.drop_index('ix_raw_items_pending_normalization', table_name='raw_items', postgresql_where=sa.text('normalized_at IS NULL'))
    op.drop_table('raw_items')
    op.drop_table('topics')
    op.drop_index('ix_stories_trend_score_id', table_name='stories')
    op.drop_index('ix_stories_trend_ranking', table_name='stories')
    op.drop_index('ix_stories_title_tokens', table_name='stories', postgresql_using='gin')
    op.drop_index('ix_stories_rising_score_id', table_name='stories')
    op.drop_index('ix_stories_rising_ranking', table_name='stories')
    op.drop_index(op.f('ix_stories_last_activity_at'), table_name='stories')
    op.drop_table('stories')
    op.drop_table('sources')
