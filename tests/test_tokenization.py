"""Reducing a headline to something comparable."""

from __future__ import annotations

import pytest

from app.domain.limits import MAX_TITLE_TOKENS
from app.services.tokenization import (
    alias_of,
    fingerprint,
    is_version,
    normalize_version,
    tokenize,
    versions_agree,
)


def test_fingerprint_ignores_case_and_punctuation() -> None:
    assert fingerprint("OpenAI Releases Nova!") == fingerprint("openai releases nova")


def test_fingerprint_ignores_accents() -> None:
    assert fingerprint("Café API") == "cafe api"


def test_fingerprint_keeps_stopwords() -> None:
    """It is an exact-match key, not a summary."""
    assert fingerprint("Go 1.27 is out") == "go 1.27 is out"


def test_tokens_drop_grammar_and_keep_subjects() -> None:
    assert tokenize("The state of Rust in 2026") == ["state", "rust", "2026"]


def test_an_embedded_link_is_not_a_topic() -> None:
    """Bluesky posts carry their URL in the text; its fragments are not words."""
    assert tokenize("The Amazon tax https://seths.blog/2026/08/the-amazon-tax") == [
        "amazon",
        "tax",
    ]


def test_tokens_that_differ_only_past_the_cap_collapse_to_one() -> None:
    long = "x" * 70
    assert tokenize(f"{long}aaa {long}bbb") == [("x" * 64)]


def test_version_numbers_survive_as_single_tokens() -> None:
    assert "1.90.0" in tokenize("Announcing Rust 1.90.0")
    assert "node.js" in tokenize("Node.js 24 released")


def test_tokens_are_deduplicated_and_bounded() -> None:
    tokens = tokenize(" ".join(f"word{index}" for index in range(100)))

    assert len(tokens) == MAX_TITLE_TOKENS
    assert len(set(tokens)) == len(tokens)


def test_single_characters_are_dropped() -> None:
    assert tokenize("A b Rust") == ["rust"]


@pytest.mark.parametrize("token", ["1.90", "v2", "3.14.0", "v1"])
def test_version_shapes_are_recognized(token: str) -> None:
    assert is_version(token) is True


@pytest.mark.parametrize("token", ["2026", "19", "08", "5223"])
def test_bare_integers_are_not_versions(token: str) -> None:
    """A version must be dotted or v-prefixed.

    Accepting bare integers pulled in date and identifier fragments: two
    different Node.js releases dated "2026-08-03" agreed on "08" and were
    awarded the *agreement* bonus. The cost is that "Postgres 19" carries no
    version signal -- which removes evidence rather than inverting it.
    """
    assert is_version(token) is False


def test_only_the_most_specific_versions_are_compared() -> None:
    """An incidental match must not be able to mask a real conflict."""
    assert versions_agree({"26.6.0", "1.0"}, {"24.19.0", "1.0"}) is False


def test_trailing_zeroes_do_not_make_a_different_release() -> None:
    assert normalize_version("1.90.0") == normalize_version("1.90")


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ({"1.90"}, {"1.90.0"}, True),
        ({"3.14"}, {"3.13"}, False),
        ({"1.37"}, {"1.36"}, False),
        ({"26.6.0"}, {"24.19.0"}, False),
        (set(), {"1.0"}, None),
        ({"1.0"}, set(), None),
    ],
)
def test_version_agreement(left: set[str], right: set[str], expected: bool | None) -> None:
    assert versions_agree(left, right) is expected


def test_spelling_variants_are_matched() -> None:
    assert alias_of("postgres", frozenset({"postgresql", "beta"})) == "postgresql"


def test_different_products_that_look_alike_are_not_matched() -> None:
    """openssl and openssh differ by one character and are unrelated."""
    assert alias_of("openssl", frozenset({"openssh"})) is None
