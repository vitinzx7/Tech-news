"""Turning a raw item into the canonical form the pipeline queries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.domain.enums import ItemType
from app.domain.models import RawItem
from app.services.normalization import normalize
from tests.factories import NOW, make_raw_item, make_source


def raw(**overrides: Any) -> RawItem:
    return make_raw_item(make_source(), **overrides)


def test_the_canonical_url_and_its_digest_are_derived() -> None:
    item = normalize(raw(url="https://WWW.Example.com/post/?utm_source=hn#top"))

    assert item is not None
    assert item.url == "https://example.com/post"
    assert item.domain == "example.com"
    assert item.url_hash is not None and len(item.url_hash) == 64


def test_two_sources_linking_the_same_page_produce_the_same_digest() -> None:
    """This is what makes "same page" an index lookup instead of a guess."""
    left = normalize(raw(url="https://blog.rust-lang.org/2026/08/07/Rust-1.90.0.html"))
    right = normalize(
        raw(url="https://www.blog.rust-lang.org/2026/08/07/Rust-1.90.0.html?utm_campaign=x")
    )

    assert left is not None and right is not None
    assert left.url_hash == right.url_hash


def test_an_unusable_url_leaves_the_link_fields_empty() -> None:
    item = normalize(raw(url=None))

    assert item is not None
    assert (item.url, item.url_hash, item.domain) == (None, None, None)


def test_the_headline_is_reduced_for_comparison() -> None:
    item = normalize(raw(title="  OpenAI Releases Nova!  "))

    assert item is not None
    assert item.title == "OpenAI Releases Nova!"
    assert item.title_fingerprint == "openai releases nova"
    assert item.title_tokens == ["openai", "releases", "nova"]


def test_residual_markup_is_removed_from_the_title() -> None:
    item = normalize(raw(title="Rust <b>1.90</b> released"))

    assert item is not None
    assert item.title == "Rust 1.90 released"


def test_an_item_without_a_readable_headline_is_dropped() -> None:
    """It could never match anything, so storing it would only add noise."""
    assert normalize(raw(title=None)) is None
    assert normalize(raw(title="   ")) is None
    assert normalize(raw(title="<p></p>")) is None


def test_metrics_are_read_from_the_shared_names() -> None:
    item = normalize(raw(raw_metadata={"score": 120, "comments": 40, "likes": 5}))

    assert item is not None
    assert (item.score, item.comments, item.likes) == (120, 40, 5)
    assert item.shares is None


def test_a_metric_a_source_does_not_report_stays_null() -> None:
    """Null and zero are different: "not reported" is not "nobody liked it"."""
    item = normalize(raw(raw_metadata={"score": 0}))

    assert item is not None
    assert item.score == 0
    assert item.likes is None


def test_a_nonsense_metric_is_ignored() -> None:
    item = normalize(raw(raw_metadata={"score": "many", "comments": -3, "likes": True}))

    assert item is not None
    assert (item.score, item.comments, item.likes) == (None, None, None)


def test_the_publication_time_is_carried_over() -> None:
    item = normalize(raw(published_at=NOW))

    assert item is not None
    assert item.published_at == NOW


def test_an_undated_item_falls_back_to_when_it_was_collected() -> None:
    """Keeps the column non-null so no recency query has to branch on null."""
    collected = NOW - timedelta(hours=3)
    source = make_source()
    item = make_raw_item(source, published_at=None)
    item.collected_at = collected

    normalized = normalize(item)

    assert normalized is not None
    assert normalized.published_at == collected


def test_an_item_neither_dated_nor_yet_stored_falls_back_to_now() -> None:
    source = make_source()
    item = make_raw_item(source, published_at=None)
    item.collected_at = None  # type: ignore[assignment]

    normalized = normalize(item)

    assert normalized is not None
    assert (datetime.now(tz=UTC) - normalized.published_at) < timedelta(seconds=5)


def test_identity_and_type_are_preserved() -> None:
    source = make_source()
    item = make_raw_item(source, item_type=ItemType.RELEASE)

    normalized = normalize(item)

    assert normalized is not None
    assert normalized.raw_item_id == item.id
    assert normalized.source_id == source.id
    assert normalized.item_type is ItemType.RELEASE
    assert normalized.story_id is None


def test_normalizing_twice_gives_the_same_answer() -> None:
    """It is a pure function of the stored row, so the corpus can be replayed."""
    item = make_raw_item(make_source())

    first, second = normalize(item), normalize(item)

    assert first is not None and second is not None
    assert (first.title_fingerprint, first.url_hash, first.title_tokens) == (
        second.title_fingerprint,
        second.url_hash,
        second.title_tokens,
    )
