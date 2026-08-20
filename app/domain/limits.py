"""Size limits for externally supplied text, and the helper that enforces them.

Everything the collectors ingest is attacker-influenced: a feed entry can
carry a 200 MB body, a 50 MB title or a 100,000-element token list. Column
types alone are not enough protection, because a value that violates them is
still fully materialized in Python, shipped to PostgreSQL, and then *aborts
the surrounding transaction* -- so one hostile item destroys the whole ingest
batch it travelled with. These limits are therefore applied in Python before
an ORM object exists, and repeated as column types so the database is a
second line rather than the only one.
"""

from __future__ import annotations

MAX_TITLE_LENGTH = 500
MAX_CONTENT_LENGTH = 20_000
MAX_URL_LENGTH = 2_048
MAX_AUTHOR_LENGTH = 200
MAX_EXTERNAL_ID_LENGTH = 200
MAX_DOMAIN_LENGTH = 253

#: A title capped at 500 characters cannot honestly yield more than a few
#: dozen significant words; the cap exists because each token costs an entry
#: in a GIN index that deduplication depends on.
MAX_TITLE_TOKENS = 32
MAX_TOKEN_LENGTH = 64

#: Serialized size ceiling for the per-item metadata blob.
MAX_RAW_METADATA_BYTES = 64 * 1024


def truncate(value: str | None, limit: int) -> str | None:
    """Cut ``value`` down to ``limit`` characters, preserving ``None``."""
    if value is None:
        return None
    return value[:limit]


def truncate_tokens(tokens: list[str] | None) -> list[str]:
    """Bound both the number of tokens and the length of each one."""
    if not tokens:
        return []
    return [token[:MAX_TOKEN_LENGTH] for token in tokens[:MAX_TITLE_TOKENS]]
