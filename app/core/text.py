"""Text helpers shared by the collectors and, later, the normalizer.

HTML stripping uses the standard library's ``html.parser`` instead of a
parsing dependency. Feed summaries are small and the requirement is narrow --
get readable text out, drop markup -- and ``HTMLParser`` never fetches
anything, so it adds no network surface.

One subtlety carries real weight. ``HTMLParser(convert_charrefs=True)``
decodes character references *after* markup has been removed, so a feed that
double-escapes its payload (``&amp;lt;script&amp;gt;``) comes out the other
side as live markup -- undoing exactly the sanitisation feedparser performed
upstream. References are therefore decoded explicitly and the result is swept
once more for anything that looks like a tag.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

_WHITESPACE = re.compile(r"\s+")
#: PostgreSQL cannot store NUL in a text column, and ``\s`` does not match it.
#: One NUL in one feed entry aborts the multi-row INSERT the whole poll travels
#: in, and the next poll refetches the same feed and fails identically -- a
#: permanent denial of ingest for that source. The other C0 characters are
#: stripped with it because they are never content and do corrupt log lines.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
#: Deliberately narrow: only a ``<`` followed by a letter, ``/`` or ``!``
#: counts as a tag, so prose like "a < b" survives untouched.
_TAG_LIKE = re.compile(r"<[a-zA-Z/!?][^>]*>?")
#: Elements whose *content* is code or styling, not prose.
_SKIPPED_ELEMENTS = frozenset({"script", "style", "noscript", "template"})
#: Elements that imply a line break, so words do not run together.
_BLOCK_ELEMENTS = frozenset({"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"})


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        # References are handled below rather than by the parser, so decoded
        # text can never be mistaken for markup by a later stage.
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIPPED_ELEMENTS:
            self._skip_depth += 1
        elif tag in _BLOCK_ELEMENTS:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED_ELEMENTS and self._skip_depth:
            self._skip_depth -= 1
        elif tag in _BLOCK_ELEMENTS:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self._append_reference(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._append_reference(f"&#{name};")

    def _append_reference(self, reference: str) -> None:
        if not self._skip_depth:
            self.parts.append(html.unescape(reference))


def strip_html(value: str | None) -> str | None:
    """Return the readable text of an HTML fragment, whitespace collapsed.

    The result is plain text: every collector relies on this, so nothing
    downstream has to wonder whether stored text may contain markup.
    """
    if value is None:
        return None
    extractor = _TextExtractor()
    try:
        extractor.feed(value)
        extractor.close()
        text = "".join(extractor.parts)
    except Exception:  # noqa: BLE001 - malformed markup must not break ingest
        text = html.unescape(_TAG_LIKE.sub(" ", value))
    # Second pass: decoding references can reveal markup that was escaped in
    # the source precisely so the first pass would not see it.
    return collapse_whitespace(_TAG_LIKE.sub(" ", text))


def collapse_whitespace(value: str) -> str:
    """Turn any run of whitespace into a single space, dropping control bytes."""
    return _WHITESPACE.sub(" ", _CONTROL.sub("", value)).strip()


def first_line(value: str | None, limit: int) -> str | None:
    """A short single-line summary, for sources whose items have no title."""
    if value is None:
        return None
    text = collapse_whitespace(value)
    if not text:
        return None
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"
