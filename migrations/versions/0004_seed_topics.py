"""seed the initial technology topic catalogue

Revision ID: 0004_seed_topics
Revises: 0003_one_url_per_source
Create Date: 2026-08-20
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_seed_topics"
down_revision: str | None = "0003_one_url_per_source"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TOPICS = (
    (
        "artificial-intelligence",
        "Artificial Intelligence",
        "Machine learning, generative AI, models and AI products.",
    ),
    (
        "cybersecurity",
        "Cybersecurity",
        "Vulnerabilities, attacks, defenses, identity and software security.",
    ),
    (
        "programming",
        "Programming",
        "Programming languages, frameworks, runtimes and developer tooling.",
    ),
    (
        "cloud",
        "Cloud",
        "Cloud platforms, containers, orchestration and infrastructure tooling.",
    ),
    ("linux", "Linux", "The Linux kernel, distributions and Linux system software."),
    (
        "hardware",
        "Hardware",
        "Processors, accelerators, devices and semiconductor technology.",
    ),
    (
        "open-source",
        "Open Source",
        "Open-source projects, communities, licenses and maintainership.",
    ),
    (
        "science",
        "Science",
        "Scientific computing, research, space and emerging science.",
    ),
    (
        "startups",
        "Startups",
        "Startups, venture funding, acquisitions and technology businesses.",
    ),
)


def upgrade() -> None:
    statement = sa.text(
        """
        INSERT INTO topics (id, slug, name, description)
        VALUES (CAST(:id AS uuid), :slug, :name, :description)
        ON CONFLICT (slug) DO NOTHING
        """
    )
    op.get_bind().execute(
        statement,
        [
            {
                "id": str(_topic_id(slug)),
                "slug": slug,
                "name": name,
                "description": description,
            }
            for slug, name, description in TOPICS
        ],
    )


def downgrade() -> None:
    statement = sa.text(
        """
        DELETE FROM topics AS topic
        WHERE topic.id = CAST(:id AS uuid)
          AND NOT EXISTS (
              SELECT 1 FROM story_topics AS link WHERE link.topic_id = topic.id
          )
        """
    )
    op.get_bind().execute(
        statement,
        [{"id": str(_topic_id(slug))} for slug, _name, _description in TOPICS],
    )


def _topic_id(slug: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"https://tech-signals.local/topics/{slug}")
