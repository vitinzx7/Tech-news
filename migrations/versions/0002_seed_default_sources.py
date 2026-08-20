"""seed default sources

Ships a working set of sources so that ``docker compose up`` produces a system
that actually collects something, instead of an empty database with no
indication of what a source row should look like.

Every URL and repository here was verified to respond at the time of writing.
Operators are expected to edit, disable or extend these rows afterwards --
sources are configuration, and this migration only supplies the defaults. The
insert is idempotent on ``slug``, so re-running it never duplicates a row and
never overwrites an operator's changes.

Revision ID: 0002_seed_sources
Revises: 24b6874b9b7d
Create Date: 2026-08-20
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_seed_sources"
down_revision: str | None = "24b6874b9b7d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# slug, name, kind, collector, weight, poll seconds, config
SOURCES: list[tuple[str, str, str, str, float, int, dict[str, object]]] = [
    (
        "hackernews",
        "Hacker News",
        "social",
        "hackernews",
        1.0,
        300,
        {"listing": "top", "limit": 60},
    ),
    (
        "github-releases",
        "GitHub Releases",
        "development",
        "github",
        1.4,
        1800,
        {
            "repositories": [
                "rust-lang/rust",
                "nodejs/node",
                "kubernetes/kubernetes",
                "denoland/deno",
                "oven-sh/bun",
                "pytorch/pytorch",
                "ollama/ollama",
                "astral-sh/uv",
            ],
            "releases_per_repo": 3,
        },
    ),
    # -- News ----------------------------------------------------------
    ("rss-lwn", "LWN.net", "news", "rss", 1.3, 900, {"url": "https://lwn.net/headlines/newrss"}),
    (
        "rss-arstechnica",
        "Ars Technica",
        "news",
        "rss",
        1.1,
        900,
        {"url": "https://feeds.arstechnica.com/arstechnica/technology-lab"},
    ),
    (
        "rss-phoronix",
        "Phoronix",
        "news",
        "rss",
        1.0,
        900,
        {"url": "https://www.phoronix.com/rss.php"},
    ),
    # -- Official project and vendor blogs -----------------------------
    (
        "rss-rust-blog",
        "Rust Blog",
        "official",
        "rss",
        1.5,
        1800,
        {"url": "https://blog.rust-lang.org/feed.xml"},
    ),
    (
        "rss-go-blog",
        "Go Blog",
        "official",
        "rss",
        1.5,
        1800,
        {"url": "https://go.dev/blog/feed.atom"},
    ),
    (
        "rss-python-insider",
        "Python Insider",
        "official",
        "rss",
        1.5,
        1800,
        {"url": "https://blog.python.org/feeds/posts/default"},
    ),
    (
        "rss-kubernetes",
        "Kubernetes Blog",
        "official",
        "rss",
        1.4,
        1800,
        {"url": "https://kubernetes.io/feed.xml"},
    ),
    (
        "rss-cloudflare",
        "Cloudflare Blog",
        "official",
        "rss",
        1.3,
        1800,
        {"url": "https://blog.cloudflare.com/rss/"},
    ),
    (
        "rss-aws",
        "AWS News Blog",
        "official",
        "rss",
        1.2,
        1800,
        {"url": "https://aws.amazon.com/blogs/aws/feed/"},
    ),
    (
        "rss-github-blog",
        "GitHub Blog",
        "official",
        "rss",
        1.2,
        1800,
        {"url": "https://github.blog/feed/"},
    ),
    (
        "rss-openai",
        "OpenAI News",
        "official",
        "rss",
        1.3,
        1800,
        {"url": "https://openai.com/news/rss.xml"},
    ),
    # -- Social --------------------------------------------------------
    (
        "bluesky-tech",
        "Bluesky Tech Feeds",
        "social",
        "bluesky",
        0.9,
        600,
        {
            "feeds": [
                "at://did:plc:cndfx4udwgvpjaakvxvh7wm5/app.bsky.feed.generator/flipboard-tech",
                "at://did:plc:ke6e3skfhjdsnky5d3ojauh3/app.bsky.feed.generator/news-tech",
            ],
            "limit": 50,
        },
    ),
]

SLUGS = [row[0] for row in SOURCES]


def upgrade() -> None:
    statement = sa.text(
        """
        INSERT INTO sources
            (id, slug, name, kind, collector, config, weight, enabled, poll_interval_seconds)
        VALUES
            (gen_random_uuid(), :slug, :name, :kind, :collector, CAST(:config AS jsonb),
             :weight, true, :poll_interval_seconds)
        ON CONFLICT (slug) DO NOTHING
        """
    )
    op.get_bind().execute(
        statement,
        [
            {
                "slug": slug,
                "name": name,
                "kind": kind,
                "collector": collector,
                "config": json.dumps(config),
                "weight": weight,
                "poll_interval_seconds": interval,
            }
            for slug, name, kind, collector, weight, interval, config in SOURCES
        ],
    )


def downgrade() -> None:
    # Only the rows this migration introduced, and only while they have never
    # been polled: deleting a source cascades to everything collected from it,
    # so a source that is already carrying data is left in place.
    op.get_bind().execute(
        sa.text("DELETE FROM sources WHERE slug = ANY(:slugs) AND last_polled_at IS NULL"),
        {"slugs": SLUGS},
    )
