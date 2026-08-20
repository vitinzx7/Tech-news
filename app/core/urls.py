"""URL canonicalization.

Two sources publishing the same article rarely publish the same URL string:
one adds ``utm_source``, another uses ``www``, a third appends a trailing
slash. Reducing every URL to one canonical form is what turns "same link" from
a guess into an exact, index-backed match -- the strongest signal
deduplication has.

Two rules govern everything here:

* **Only decoration is removed.** Anything that could change *which page* a
  URL names -- case in the path, ordinary query parameters, ``index.html`` --
  is left alone, because merging two different pages is worse than failing to
  merge two identical ones.
* **When in doubt, return ``None``.** A URL this module cannot canonicalize
  confidently loses its (then unreliable) URL signal. That is a small loss;
  truncating or guessing produces a *wrong* canonical form, which is published
  as a link and hashed into a false exact match.
"""

from __future__ import annotations

import hashlib
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.domain.limits import MAX_URL_LENGTH, is_http_url

#: Query parameters that identify a *campaign* or a *share*, not a page. Kept
#: deliberately short: dropping a parameter that actually selects content
#: would silently merge two different pages into one. Every entry here was
#: either observed in collected data or is an unambiguous industry tracker.
TRACKING_PARAMETERS = frozenset(
    {
        "cmp",
        "dclid",
        "fbclid",
        "gbraid",
        "gclid",
        "igshid",
        "link_source",
        "mc_cid",
        "mc_eid",
        "mibextid",
        "msclkid",
        "ref",
        "ref_src",
        "taid",
        "wbraid",
        "wt_mc",
        "yclid",
        "_hsenc",
        "_hsmi",
    }
)
#: ``at_campaign``/``at_medium`` (BBC) and ``utm_*`` come in families.
TRACKING_PREFIXES = ("utm_", "at_")
DEFAULT_PORTS = {"http": 80, "https": 443}


def canonicalize_url(url: str | None) -> str | None:
    """Return the canonical form of ``url``, or ``None`` if it is unusable."""
    if url is None:
        return None
    url = url.strip()
    if not is_http_url(url):
        return None

    try:
        parts = urlsplit(url)
        # `port` is a lazily-parsed property: reading it outside this guard
        # lets a crafted `:99999` or `:abc` raise out of normalization, which
        # aborts the batch and leaves it queued to fail again forever.
        port = parts.port
        raw_host = parts.hostname
    except ValueError:
        return None
    if not raw_host:
        return None

    host = _canonical_host(raw_host)
    if host is None:
        return None

    scheme = parts.scheme.lower()
    # An IPv6 literal must keep its brackets or the result is not a URL.
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != DEFAULT_PORTS.get(scheme):
        netloc = f"{netloc}:{port}"

    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"

    query = urlencode(sorted(_keep_meaningful(parts.query)))
    # The fragment never reaches the server, so it cannot distinguish pages.
    canonical = urlunsplit((scheme, netloc, path, query, ""))
    if len(canonical) > MAX_URL_LENGTH:
        # Percent-encoding can grow a URL well past its input length.
        # Truncating would mint a valid-looking URL that names a different
        # page -- and give two different pages the same digest.
        return None
    return canonical


def _canonical_host(raw_host: str) -> str | None:
    """Lowercase, IDNA-encode and strip a leading ``www.``.

    IDNA matters for more than tidiness: ``.lower()`` is not UTS-46, so
    ``ⓔxample.test`` and a Cyrillic-a homograph would otherwise be stored
    verbatim -- a canonical URL naming a different host than the one it points
    at, and a homograph string the API would later render.
    """
    host = raw_host.lower().rstrip(".")
    if not host:
        return None
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except (UnicodeError, UnicodeDecodeError):
            return None
    # Only when a registrable name survives: "www.com" is a real domain.
    if host.startswith("www.") and host.count(".") >= 2:
        host = host[4:]
    return host or None


def _keep_meaningful(query: str) -> list[tuple[str, str]]:
    return [
        (key, value)
        for key, value in parse_qsl(query, keep_blank_values=True)
        if key.lower() not in TRACKING_PARAMETERS
        and not key.lower().startswith(TRACKING_PREFIXES)
    ]


def url_digest(canonical_url: str | None) -> str | None:
    """Hash a canonical URL for indexing.

    Indexing the digest rather than the URL keeps the index small and
    side-steps btree key-length limits on pathological URLs.
    """
    if not canonical_url:
        return None
    return hashlib.sha256(canonical_url.encode()).hexdigest()


def host_of(canonical_url: str | None) -> str | None:
    """The hostname of a canonical URL.

    This is the host, not the registrable domain: telling ``bbc.co.uk`` from
    ``co.uk`` needs the Public Suffix List, and a whole dependency to make a
    weak deduplication signal slightly better is not a trade worth making.
    """
    if not canonical_url:
        return None
    try:
        return urlsplit(canonical_url).hostname or None
    except ValueError:
        return None
