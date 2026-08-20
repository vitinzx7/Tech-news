"""Deciding whether two items are about the same happening.

There is no language model here, and none is needed. The signals are:

1. **the canonical URL** -- if two items point at the same page they are the
   same page, full stop;
2. **the fingerprint** -- identical headlines, modulo case and punctuation;
3. **shared significant words**, weighted so a project name counts far more
   than the word "released";
4. **word-order-insensitive string similarity**, which catches rewording that
   token overlap alone misses;
5. **time**, because two headlines a month apart are not the same news even
   when they read alike.

The publishing host is deliberately *not* a signal. It looked like one, but
for an aggregator every item shares a host -- ``bsky.app`` for every Bluesky
post -- so it awarded a flat bonus to every pair from the same source, which
is not the same claim as "same publisher".

The expensive part is not the comparison, it is *choosing what to compare
against*. Comparing every new item to every stored item is quadratic in the
size of the archive and gets slower forever. Instead candidates are fetched by
index -- exact URL digest, exact fingerprint, or overlapping tokens -- inside
a time window, and capped. That turns "compare against everything" into
"compare against a few dozen plausible neighbours".
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.config import Settings
from app.domain.models import NormalizedItem
from app.services.tokenization import (
    alias_of,
    is_version,
    token_weight,
    versions_agree,
    weighted_size,
)


@dataclass(frozen=True, slots=True)
class Signature:
    """The parts of an item that decide whether it duplicates another.

    A value object rather than the ORM row, so similarity can be reasoned
    about -- and tested -- without a database anywhere near it.
    """

    title_fingerprint: str
    title_tokens: frozenset[str]
    published_at: datetime
    url_hash: str | None = None
    domain: str | None = None
    source_id: uuid.UUID | None = None

    @classmethod
    def of(cls, item: NormalizedItem) -> Signature:
        return cls(
            title_fingerprint=item.title_fingerprint,
            title_tokens=frozenset(item.title_tokens),
            published_at=item.published_at,
            url_hash=item.url_hash,
            domain=item.domain,
            source_id=item.source_id,
        )


@dataclass(frozen=True, slots=True)
class SimilarityWeights:
    """How much each signal contributes before the version adjustment.

    The defaults were calibrated against a labelled corpus of headline pairs
    (``tests/test_deduplication.py``), not chosen by intuition.
    """

    tokens: float = 0.70
    phrasing: float = 0.18
    recency: float = 0.12


DEFAULT_WEIGHTS = SimilarityWeights()

#: Two headlines naming the same release are almost certainly the same event.
VERSION_AGREEMENT_BONUS = 0.18
#: ...and two naming different releases are almost certainly not, however
#: alike the rest of the words are. "Python 3.14 released" and "Python 3.13
#: released" share every word but one and are separate happenings.
VERSION_CONFLICT_PENALTY = 0.45
#: A differently-spelled match ("postgres"/"postgresql") is good evidence, but
#: not quite as good as an identical one.
ALIAS_CREDIT = 0.85
#: Applied when everything two headlines share is boilerplate. "New release
#: announced" and "New release announced" are word-for-word identical and say
#: nothing about *what* was released, so agreement between them is worthless.
NO_SPECIFIC_OVERLAP_PENALTY = 0.5


def similarity(
    left: Signature,
    right: Signature,
    *,
    window: timedelta,
    weights: SimilarityWeights = DEFAULT_WEIGHTS,
) -> float:
    """Score how likely two items are to be about the same happening, 0.0-1.0."""
    if left.url_hash is not None and left.url_hash == right.url_hash:
        return 1.0
    if (
        left.title_fingerprint
        and left.title_fingerprint == right.title_fingerprint
        and _carries_signal(left.title_tokens)
    ):
        # Identical headlines are the same story -- unless the headline is
        # pure boilerplate ("New release announced"), which two unrelated
        # projects can publish word for word.
        return 0.97

    overlap = _overlap(left.title_tokens, right.title_tokens)
    if overlap == 0.0:
        # No word in common, not even a spelling variant. Publishing at the
        # same moment from the same host is not evidence of anything on its
        # own, so the context signals never get to accumulate a score by
        # themselves.
        return 0.0

    score = (
        weights.tokens * overlap
        + weights.phrasing * _phrasing(left.title_fingerprint, right.title_fingerprint)
        + weights.recency * _recency_factor(left.published_at, right.published_at, window)
    )

    if not _shares_something_specific(left.title_tokens, right.title_tokens):
        score *= NO_SPECIFIC_OVERLAP_PENALTY

    agreement = versions_agree(_versions(left.title_tokens), _versions(right.title_tokens))
    if agreement is True:
        score += VERSION_AGREEMENT_BONUS
    elif agreement is False:
        score *= VERSION_CONFLICT_PENALTY

    return round(max(0.0, min(1.0, score)), 4)


def _carries_signal(tokens: frozenset[str]) -> bool:
    """Whether a headline says anything specific at all."""
    return any(token_weight(token) == 1.0 for token in tokens)


def _shares_something_specific(left: frozenset[str], right: frozenset[str]) -> bool:
    """Whether the words two headlines have in common identify anything."""
    return any(token_weight(token) == 1.0 for token in left & right)


def _versions(tokens: frozenset[str]) -> set[str]:
    return {token for token in tokens if is_version(token)}


def _overlap(left: frozenset[str], right: frozenset[str]) -> float:
    """Dice coefficient over weighted tokens, tolerant of spelling variants.

    Dice rather than Jaccard because a longer headline about the same event
    ("Nova AI model released by OpenAI" vs "OpenAI releases Nova") adds words
    to the union, and Jaccard punishes that far more than it should. It also
    puts both sizes in the denominator, which is what makes token-stuffing
    counter-productive: adding words lowers the score.

    Symmetric by construction, which matters because clustering asks "does
    this item join that story?" in one direction and "does that story accept
    this item?" in the other. Alias matching is greedy, so the answer depends
    on which side is walked; fixing the order by content rather than by
    argument position is what makes the two questions agree.
    """
    if not left or not right:
        return 0.0

    walk, pool = sorted(left), sorted(right)
    if walk > pool:
        walk, pool = pool, walk

    shared = 0.0
    unmatched = set(pool)
    for token in walk:
        if token in unmatched:
            shared += token_weight(token)
            unmatched.discard(token)
            continue
        alias = alias_of(token, unmatched)
        if alias is not None:
            shared += min(token_weight(token), token_weight(alias)) * ALIAS_CREDIT
            unmatched.discard(alias)

    return 2 * shared / (weighted_size(left) + weighted_size(right))


def _phrasing(left: str, right: str) -> float:
    """Character-level similarity of the two headlines.

    A weak signal on its own -- "openssl" and "openssh" look nearly identical
    to it -- which is why its weight is small and why token overlap, where
    those are simply different words, carries the decision.

    ``SequenceMatcher.ratio()`` is not symmetric: it indexes the second
    argument, so swapping the two can move the answer by a few points.
    Ordering the pair by content makes the result independent of which side
    the caller passed first.
    """
    if not left or not right:
        return 0.0
    first, second = (left, right) if left <= right else (right, left)
    return SequenceMatcher(None, first, second).ratio()


def _recency_factor(left: datetime, right: datetime, window: timedelta) -> float:
    """1.0 for simultaneous items, falling to 0.0 at the edge of the window."""
    if window <= timedelta(0):
        return 0.0
    distance = abs(left - right)
    if distance >= window:
        return 0.0
    return 1.0 - distance / window


def is_same_item(left: Signature, right: Signature, *, window: timedelta) -> bool:
    """True when two rows are literally the same publication, not two reports of it.

    Only meaningful within one source: the same article reported by Hacker
    News and by LWN is exactly what this system exists to notice, and must
    never be collapsed.

    The window is not decoration. LWN really does publish "Security updates
    for Tuesday" every week, and a backfill replaying two years of archive in
    one batch would otherwise fold the whole series into a single row.
    """
    if left.source_id is None or left.source_id != right.source_id:
        return False
    if abs(left.published_at - right.published_at) > window:
        return False
    if left.url_hash is not None and left.url_hash == right.url_hash:
        return True
    return bool(left.title_fingerprint) and left.title_fingerprint == right.title_fingerprint


def _exact_match_predicates(signature: Signature) -> list[ColumnElement[bool]]:
    """The two lookups that are exact equality against an index."""
    matches: list[ColumnElement[bool]] = []
    if signature.url_hash is not None:
        matches.append(NormalizedItem.url_hash == signature.url_hash)
    if signature.title_fingerprint:
        matches.append(NormalizedItem.title_fingerprint == signature.title_fingerprint)
    return matches


@dataclass(frozen=True, slots=True)
class ScoredCandidate:
    item: NormalizedItem
    score: float


@dataclass(frozen=True, slots=True)
class CandidateSet:
    """Neighbours of one item, best first, plus whether the list was clipped."""

    candidates: list[ScoredCandidate]
    #: True when the row limit was reached, so the real match may be missing.
    #: Silent truncation is the failure mode worth surfacing: the cut is by
    #: recency and the ranking is by similarity, and the two are unrelated.
    truncated: bool = False

    def above(self, threshold: float) -> list[ScoredCandidate]:
        return [candidate for candidate in self.candidates if candidate.score >= threshold]

    def best(self) -> ScoredCandidate | None:
        return self.candidates[0] if self.candidates else None


async def find_candidates(
    session: AsyncSession,
    signature: Signature,
    settings: Settings,
    *,
    exclude_id: uuid.UUID | None = None,
) -> CandidateSet:
    """Fetch plausible neighbours by index, then score them.

    The two exact branches carry the time window into the index condition.
    The token branch cannot: a plain GIN index over ``title_tokens`` has no
    time column, so it returns archive-wide matches that the window then
    discards. The row limit keeps a single call bounded, but the work behind
    it grows with the archive -- a composite ``btree_gin (title_tokens,
    published_at)`` index is the fix, and is deferred to the performance pass
    rather than guessed at now.

    The limit also truncates by recency rather than by relevance, so a very
    dense neighbourhood can clip the real match. ``truncated`` on the result
    says when that happened.
    """
    window = timedelta(hours=settings.dedup_window_hours)
    since = signature.published_at - window
    until = signature.published_at + window

    matches = _exact_match_predicates(signature)
    if signature.title_tokens:
        matches.append(NormalizedItem.title_tokens.overlap(sorted(signature.title_tokens)))
    if not matches:
        return CandidateSet([])

    query = (
        select(NormalizedItem)
        .where(
            NormalizedItem.published_at >= since,
            NormalizedItem.published_at <= until,
            or_(*matches),
        )
        .order_by(NormalizedItem.published_at.desc())
        .limit(settings.dedup_max_candidates)
    )
    if exclude_id is not None:
        query = query.where(NormalizedItem.id != exclude_id)

    rows = list((await session.execute(query)).scalars())
    scored = [
        ScoredCandidate(item, similarity(signature, Signature.of(item), window=window))
        for item in rows
    ]
    scored.sort(key=lambda candidate: candidate.score, reverse=True)
    return CandidateSet(scored, truncated=len(rows) >= settings.dedup_max_candidates)


async def find_same_item(
    session: AsyncSession, signature: Signature, settings: Settings
) -> NormalizedItem | None:
    """Find an existing row that is literally this publication, if any.

    Deliberately narrow, and deliberately scoped to one source: the same
    article reported by Hacker News *and* by LWN is exactly what this system
    exists to notice and must never be collapsed. What this catches is one
    source publishing the same thing twice under different identifiers, which
    the ``(source_id, external_id)`` constraint cannot see.

    Both branches are exact-equality lookups against an index, so this stays
    cheap enough to run once per ingested item.
    """
    if signature.source_id is None:
        return None
    matches = _exact_match_predicates(signature)
    if not matches:
        return None

    window = timedelta(hours=settings.dedup_window_hours)
    query = (
        select(NormalizedItem)
        .where(
            NormalizedItem.source_id == signature.source_id,
            NormalizedItem.published_at >= signature.published_at - window,
            NormalizedItem.published_at <= signature.published_at + window,
            or_(*matches),
        )
        .limit(1)
    )
    return (await session.execute(query)).scalars().first()
