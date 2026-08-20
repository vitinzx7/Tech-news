"""HTML stripping and text shortening.

The interesting cases are the adversarial ones: feeds control this input, and
the invariant every collector advertises is that stored text is plain text.
"""

from __future__ import annotations

import pytest

from app.core.text import collapse_whitespace, first_line, strip_html


def test_markup_is_removed_and_text_kept() -> None:
    assert strip_html("<p>The <b>new</b> release.</p>") == "The new release."


def test_script_and_style_bodies_are_dropped() -> None:
    html = "<p>Real text</p><script>alert(1)</script><style>body{}</style>"

    assert strip_html(html) == "Real text"


def test_block_elements_become_spaces() -> None:
    assert strip_html("<div>one</div><div>two</div>") == "one two"


def test_escaped_markup_does_not_come_back_to_life() -> None:
    """feedparser escapes hostile markup; decoding it again would undo that."""
    assert strip_html("&lt;script&gt;alert(1)&lt;/script&gt;") == "alert(1)"


def test_double_escaped_markup_stays_inert() -> None:
    result = strip_html("&amp;lt;img src=x onerror=alert(1)&amp;gt; Release")

    assert result is not None
    assert "<img" not in result


def test_ordinary_comparison_operators_survive() -> None:
    """The tag sweep must not eat prose: `a < b` is not markup."""
    assert strip_html("a &lt; b and 5 &gt; 3") == "a < b and 5 > 3"


def test_named_and_numeric_references_are_decoded() -> None:
    assert strip_html("Caf&eacute; &#8212; API") == "Café — API"


def test_none_passes_through() -> None:
    assert strip_html(None) is None


@pytest.mark.parametrize(
    "value",
    [
        "<" * 5000,
        "<div>" * 5000,
        "</p>" * 5000,
        "<!-- unterminated",
        "<![CDATA[" * 1000,
        "&" * 5000,
        "&lt;" * 5000,
        "<" + "a" * 50_000 + ">",
    ],
)
def test_pathological_markup_terminates(value: str) -> None:
    """A feed body is attacker-controlled; the parser must not loop or recurse."""
    assert strip_html(value) is not None


def test_whitespace_including_newlines_collapses() -> None:
    assert collapse_whitespace("a\n\n  b\tc ") == "a b c"


def test_first_line_shortens_with_an_ellipsis() -> None:
    result = first_line("word " * 100, 20)

    assert result is not None
    assert len(result) == 20
    assert result.endswith("…")


def test_first_line_leaves_short_text_alone() -> None:
    assert first_line("short", 20) == "short"


def test_first_line_of_blank_text_is_none() -> None:
    assert first_line("   \n ", 20) is None
