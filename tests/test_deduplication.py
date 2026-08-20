"""Deciding whether two items are about the same happening.

The centre of this file is a labelled corpus of headline pairs. It is not a
sample of real traffic -- every negative is a deliberate near-miss, the cases
a naive string comparison gets wrong -- so the numbers it produces are a floor,
not an estimate. Its job is to make the calibration visible and to fail loudly
when a change to the scorer quietly moves the line.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import Settings
from app.services.deduplication import (
    Signature,
    SimilarityWeights,
    is_same_item,
    similarity,
)
from app.services.tokenization import fingerprint, tokenize

NOW = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
WINDOW = timedelta(hours=48)


def sig(
    title: str,
    *,
    hours_ago: float = 0,
    url_hash: str | None = None,
    domain: str | None = None,
    source_id: uuid.UUID | None = None,
) -> Signature:
    return Signature(
        title_fingerprint=fingerprint(title),
        title_tokens=frozenset(tokenize(title)),
        published_at=NOW - timedelta(hours=hours_ago),
        url_hash=url_hash,
        domain=domain,
        source_id=source_id,
    )


def score(left: str, right: str, **kwargs: object) -> float:
    return similarity(sig(left, **kwargs), sig(right), window=WINDOW)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# The labelled corpus
# --------------------------------------------------------------------------

#: Pairs that report the same happening.
SAME_STORY = [
    ("OpenAI releases Nova", "OpenAI launches Nova model"),
    ("OpenAI releases Nova", "Nova AI model released by OpenAI"),
    ("OpenAI launches Nova model", "Nova AI model released by OpenAI"),
    ("Rust 1.90 released", "Announcing Rust 1.90.0"),
    ("Go 1.27 is released", "Go 1.27 Release Notes"),
    ("Python 3.14 released with free-threaded mode", "Python 3.14 ships free-threaded CPython"),
    ("Critical OpenSSL vulnerability CVE-2026-1234", "CVE-2026-1234: critical flaw in OpenSSL"),
    (
        "Kubernetes 1.37 adds in-place pod resizing",
        "In-place pod resizing lands in Kubernetes 1.37",
    ),
    (
        "Cloudflare outage takes down large parts of the web",
        "Large parts of the web down after Cloudflare outage",
    ),
    ("Postgres 19 beta 1 available for testing", "PostgreSQL 19 Beta 1 Released"),
    ("Bun 1.3 improves Node compatibility", "Bun 1.3 released with better Node.js compatibility"),
    ("Linux 6.20 merge window opens", "The 6.20 merge window opens"),
]

#: Pairs that do not -- each one chosen because it *looks* like it might.
DIFFERENT_STORIES = [
    ("OpenAI releases Nova", "Anthropic releases Claude 5"),
    ("Rust 1.90 released", "Go 1.27 released"),
    ("Python 3.14 released", "Python 3.13 released"),
    ("Kubernetes 1.37 released", "Kubernetes 1.36 released"),
    ("New release announced", "New release announced"),
    ("Critical OpenSSL vulnerability", "Critical OpenSSH vulnerability"),
    ("Show HN: I built a database", "Show HN: I built a text editor"),
    ("AWS launches new region in Berlin", "Azure launches new region in Berlin"),
    ("Deno 2.9 released", "Bun 1.3 released"),
    ("GitHub Copilot updates", "GitLab Duo updates"),
    ("The state of Rust in 2026", "The state of Go in 2026"),
]

#: Undecidable from the headline alone: the token sets are identical and only
#: one preposition differs. Recorded so the limitation is visible rather than
#: discovered later; a semantic model is the fix, not a heavier heuristic.
KNOWN_FALSE_POSITIVES = [("Why we moved off Kubernetes", "Why we moved to Kubernetes")]


@pytest.fixture
def threshold(collector_settings: Settings) -> float:
    return collector_settings.dedup_similarity_threshold


@pytest.mark.parametrize(("left", "right"), SAME_STORY)
def test_reports_of_the_same_happening_score_above_the_threshold(
    left: str, right: str, threshold: float
) -> None:
    assert score(left, right) >= threshold


@pytest.mark.parametrize(("left", "right"), DIFFERENT_STORIES)
def test_different_happenings_score_below_the_shortcut(left: str, right: str) -> None:
    """None of them may reach the "certainly the same" band."""
    assert score(left, right) < 0.8


#: The near-misses the lexical scorer cannot separate. Every one has the same
#: shape: two headlines identical except for the entity they are about. A
#: model that knows OpenSSL is not OpenSSH would fix them; no amount of extra
#: string arithmetic will. Listed rather than hidden, and asserted on so that
#: a change which adds a fifth fails here.
UNSEPARABLE_NEAR_MISSES = 4


def test_the_corpus_separates_at_the_configured_threshold(threshold: float) -> None:
    """The calibration the default threshold was chosen from, made explicit."""
    same = [score(left, right) for left, right in SAME_STORY]
    different = [score(left, right) for left, right in DIFFERENT_STORIES]

    recalled = sum(value >= threshold for value in same)
    merged = sum(value >= threshold for value in different)

    assert recalled == len(same), f"missed {len(same) - recalled} true pairs"
    assert merged <= UNSEPARABLE_NEAR_MISSES, f"{merged} near-misses merged"
    # A real separation claim: the weakest true pair must beat the strongest
    # thing the scorer is confident about among the negatives.
    assert min(same) > sorted(different)[-UNSEPARABLE_NEAR_MISSES - 1]


def test_a_version_conflict_is_never_overridden(threshold: float) -> None:
    """The one separation the scorer does guarantee, and the most valuable one.

    Consecutive releases of the same project share every word but the number,
    and they are the pairs a lexical scorer is most likely to merge.
    """
    consecutive_releases = [
        ("Python 3.14 released", "Python 3.13 released"),
        ("Kubernetes 1.37 released", "Kubernetes 1.36 released"),
        ("Node.js 24.1 is out", "Node.js 24.2 is out"),
        ("Announcing Rust 1.90.0", "Announcing Rust 1.91.0"),
    ]

    assert all(score(left, right) < threshold for left, right in consecutive_releases)


@pytest.mark.parametrize(("left", "right"), KNOWN_FALSE_POSITIVES)
def test_documented_limitation_still_behaves_as_documented(
    left: str, right: str, threshold: float
) -> None:
    """Identical token sets cannot be separated by a lexical scorer."""
    assert score(left, right) >= threshold


# --------------------------------------------------------------------------
# The individual signals
# --------------------------------------------------------------------------


def test_the_same_canonical_url_is_certainty() -> None:
    left = sig("One headline", url_hash="a" * 64)
    right = sig("A completely different headline", url_hash="a" * 64)

    assert similarity(left, right, window=WINDOW) == 1.0


def test_identical_headlines_are_near_certainty() -> None:
    assert score("Rust 1.90.0 released", "Rust 1.90.0 released!") == 0.97


def test_identical_boilerplate_headlines_are_not() -> None:
    """Two unrelated projects can publish "New release announced" word for word."""
    assert score("New release announced", "New release announced") < 0.6


def test_a_version_conflict_overrides_everything_else() -> None:
    """These share every word but the one that identifies the event."""
    assert score("Python 3.14 released", "Python 3.13 released") < 0.4


def test_a_version_match_is_strong_evidence() -> None:
    """Same words, same shape -- only the release number differs."""
    agreeing = score("Rust 1.90 released", "Announcing Rust 1.90.0")
    conflicting = score("Rust 1.90 released", "Announcing Rust 1.91.0")

    assert agreeing > conflicting


def test_a_shared_host_is_deliberately_not_a_signal() -> None:
    """For an aggregator every item shares a host, so it measured nothing.

    It read as "same publisher" and behaved as "both came from Bluesky",
    handing a flat bonus to every pair from the same source.
    """
    with_domain = similarity(
        sig("OpenAI releases Nova", domain="bsky.app"),
        sig("OpenAI launches Nova model", domain="bsky.app"),
        window=WINDOW,
    )
    without = score("OpenAI releases Nova", "OpenAI launches Nova model")

    assert with_domain == without


def test_the_score_does_not_depend_on_argument_order() -> None:
    """Clustering asks "does A join S?" and "does S accept A?" in both directions."""
    pairs = SAME_STORY + DIFFERENT_STORIES + [
        ("Postgres 19 beta released", "PostgreSQL 19 betas are released"),
    ]

    assert all(score(left, right) == score(right, left) for left, right in pairs)


def test_a_date_in_the_title_cannot_pose_as_a_version() -> None:
    """Two Node.js releases dated the same day scored 0.976 on the shared "08"."""
    left = "nodejs/node 2026-08-03, Version 26.6.0 (Current)"
    right = "nodejs/node 2026-08-03, Version 24.19.0 (LTS)"

    assert score(left, right) < 0.5


def test_items_far_apart_in_time_score_lower() -> None:
    close = score("OpenAI releases Nova", "OpenAI launches Nova model")
    distant = score("OpenAI releases Nova", "OpenAI launches Nova model", hours_ago=47)

    assert distant < close


def test_items_outside_the_window_lose_the_recency_signal_entirely() -> None:
    outside = similarity(
        sig("OpenAI releases Nova", hours_ago=100),
        sig("OpenAI launches Nova model"),
        window=WINDOW,
    )

    assert outside < score("OpenAI releases Nova", "OpenAI launches Nova model")


def test_an_empty_headline_matches_nothing() -> None:
    assert score("", "OpenAI releases Nova") == 0.0


def test_headlines_with_no_word_in_common_score_zero() -> None:
    """Same host, same instant, nothing in common: still not the same story."""
    left = sig("Cloudflare outage", domain="example.com")
    right = sig("Django 6.0 tutorial", domain="example.com")

    assert similarity(left, right, window=WINDOW) == 0.0


def test_weights_are_configurable() -> None:
    """Every signal must be tunable without editing the scorer."""
    tokens_only = SimilarityWeights(tokens=1.0, phrasing=0.0, recency=0.0)
    default = similarity(sig("Rust 1.90 released"), sig("Announcing Rust 1.90.0"), window=WINDOW)
    tuned = similarity(
        sig("Rust 1.90 released"),
        sig("Announcing Rust 1.90.0"),
        window=WINDOW,
        weights=tokens_only,
    )

    # Dropping the phrasing and recency signals must change the answer, and
    # in the direction those weights were contributing.
    assert tuned < default


def test_scores_stay_inside_the_documented_range() -> None:
    pairs = SAME_STORY + DIFFERENT_STORIES + KNOWN_FALSE_POSITIVES
    assert all(0.0 <= score(left, right) <= 1.0 for left, right in pairs)


# --------------------------------------------------------------------------
# "Literally the same publication" is a different question
# --------------------------------------------------------------------------


def test_two_sources_reporting_one_story_are_not_the_same_item() -> None:
    """Collapsing them would destroy the signal this system exists to measure."""
    hacker_news, lwn = uuid.uuid4(), uuid.uuid4()

    assert not is_same_item(
        sig("Rust 1.90 released", url_hash="a" * 64, source_id=hacker_news),
        sig("Rust 1.90 released", url_hash="a" * 64, source_id=lwn),
        window=WINDOW,
    )


def test_one_source_publishing_the_same_url_twice_is_the_same_item() -> None:
    source = uuid.uuid4()

    assert is_same_item(
        sig("Rust 1.90 released", url_hash="a" * 64, source_id=source),
        sig("Rust 1.90.0 is out", url_hash="a" * 64, source_id=source),
        window=WINDOW,
    )


def test_one_source_republishing_a_headline_is_the_same_item() -> None:
    source = uuid.uuid4()

    assert is_same_item(
        sig("Rust 1.90 released", source_id=source),
        sig("Rust 1.90 released", source_id=source),
        window=WINDOW,
    )


def test_a_weekly_series_replayed_in_one_batch_stays_separate() -> None:
    """LWN publishes "Security updates for Tuesday" every week; a backfill
    would otherwise fold two years of them into one row."""
    source = uuid.uuid4()

    assert not is_same_item(
        sig("Security updates for Tuesday", hours_ago=0, source_id=source),
        sig("Security updates for Tuesday", hours_ago=24 * 7, source_id=source),
        window=WINDOW,
    )


def test_items_without_a_source_are_never_the_same_item() -> None:
    assert not is_same_item(
        sig("Rust 1.90 released"), sig("Rust 1.90 released"), window=WINDOW
    )
