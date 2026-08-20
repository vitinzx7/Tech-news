"""URL canonicalization.

Every transformation here is a judgement about whether two URL strings name
the same page. Getting it wrong in one direction splits a story; getting it
wrong in the other merges two.
"""

from __future__ import annotations

import pytest

from app.core.urls import canonicalize_url, host_of, url_digest


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://WWW.Example.com/post", "https://example.com/post"),
        ("https://example.com/post#section", "https://example.com/post"),
        ("https://example.com/post/", "https://example.com/post"),
        ("https://example.com", "https://example.com/"),
        ("http://example.com:80/a", "http://example.com/a"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("https://example.com/a?utm_source=hn&utm_medium=x", "https://example.com/a"),
        ("https://example.com/a?fbclid=abc&id=5", "https://example.com/a?id=5"),
        ("https://example.com/a?b=2&a=1", "https://example.com/a?a=1&b=2"),
        ("  https://example.com/a  ", "https://example.com/a"),
    ],
)
def test_decoration_is_removed(raw: str, expected: str) -> None:
    assert canonicalize_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "https://example.com/Post",  # path case can select a different page
        "https://example.com/a?id=5",  # an ordinary parameter may select content
        "https://example.com/a/index.html",  # not always the same as /a/
        "https://news.ycombinator.com/item?id=123",
    ],
)
def test_meaningful_parts_are_left_alone(raw: str) -> None:
    assert canonicalize_url(raw) == raw


@pytest.mark.parametrize(
    "raw", ["javascript:alert(1)", "file:///etc/passwd", "", None, "not a url", "https://"]
)
def test_unusable_urls_become_none(raw: str | None) -> None:
    assert canonicalize_url(raw) is None


def test_the_same_page_from_two_sources_canonicalizes_identically() -> None:
    """The whole point: an exact match becomes possible across sources."""
    from_hn = "https://blog.rust-lang.org/2026/08/07/Rust-1.90.0.html"
    from_newsletter = "https://www.blog.rust-lang.org/2026/08/07/Rust-1.90.0.html/?utm_campaign=w"

    assert canonicalize_url(from_hn) == canonicalize_url(from_newsletter)
    assert url_digest(canonicalize_url(from_hn)) == url_digest(canonicalize_url(from_newsletter))


def test_digest_is_stable_and_fixed_width() -> None:
    digest = url_digest("https://example.com/a")

    assert digest is not None
    assert len(digest) == 64
    assert digest == url_digest("https://example.com/a")


def test_digest_of_nothing_is_nothing() -> None:
    assert url_digest(None) is None


def test_host_is_extracted_without_www() -> None:
    assert host_of(canonicalize_url("https://www.example.com/a")) == "example.com"
