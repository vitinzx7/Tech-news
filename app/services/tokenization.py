"""Turning a headline into something comparable.

Deduplication and clustering both need to answer "are these two headlines
about the same thing?". Comparing raw strings answers "are these the same
string?", which is a different and much less useful question. Two reductions
make the comparison possible:

* a **fingerprint** -- the headline with case, punctuation and accents removed
  -- so that ``"OpenAI Releases Nova!"`` and ``"openai releases nova"`` are
  literally equal and can be matched by an index;
* a **token set** -- the significant words -- so that ``"OpenAI releases
  Nova"`` and ``"Nova AI model released by OpenAI"`` overlap even though the
  strings barely do.

Neither needs a language model, a corpus or a dependency.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection
from difflib import SequenceMatcher

from app.domain.limits import MAX_TITLE_LENGTH, MAX_TITLE_TOKENS, MAX_TOKEN_LENGTH

#: Words carrying no topical information. Removing them keeps the token set
#: about *what happened* rather than about English grammar.
STOPWORDS = frozenset(
    """
    a an and are as at be been but by can could did do does for from had has have
    he her his how i if in into is it its me my no not of on or our out over she
    so than that the their them then there these they this those to too up us
    was we were what when where which who why will with would you your
    """.split()  # noqa: SIM905 - a wrapped block reads better than a 70-item literal
)

#: Words that appear in a large share of technology headlines. They are real
#: words, so they are kept -- two headlines both saying "released" is weak
#: evidence -- but they count for much less than a project or product name.
#: Without this, "New release announced" matches "New release announced" for
#: two entirely unrelated projects.
LOW_SIGNAL_WORDS = frozenset(
    """
    adds alpha announce announced announces announcing available beta betas
    build builds coming comments com debuts discussion drops ga general
    graduates http https introduce introduces introducing launch launched
    launches new news now open out preview public rc rc0 rc1 rc2 release
    released releases reveals rollout rolls ships shipped stable unveils
    update updated updates upgrade version versions www
    """.split()  # noqa: SIM905 - a wrapped block reads better than a long literal
)
LOW_SIGNAL_WEIGHT = 0.3

#: Letters, digits, and dots between them, so "3.14", "1.90.0" and "node.js"
#: survive as single tokens instead of shattering into fragments.
_TOKEN = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)*")
#: Bluesky posts carry their link in the post text, and the rule above happily
#: turns "https", "techcrunch.com", "2026" and "08" into full-weight topical
#: tokens. Two posts sharing nothing but a URL then look related. The link is
#: already extracted separately, so removing it here loses nothing.
_EMBEDDED_URL = re.compile(r"https?://\S+|www\.\S+")
_MIN_TOKEN_LENGTH = 2


def fold(value: str) -> str:
    """Lowercase and strip accents, so ``Café`` and ``Cafe`` compare equal."""
    decomposed = unicodedata.normalize("NFKD", value.lower())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def prepared(title: str) -> str:
    """Fold, drop embedded links, and cap -- in that order.

    The cap comes last because ``fold`` normalizes NFKD, and characters like
    U+2177 expand four-to-one into plain letters: a title inside
    ``MAX_TITLE_LENGTH`` can fold into one far larger. Deriving every artefact
    from this one bounded string is what stops the fingerprint being silently
    truncated later, which would make two visibly different headlines compare
    as identical.
    """
    return _EMBEDDED_URL.sub(" ", fold(title))[:MAX_TITLE_LENGTH]


def fingerprint(title: str) -> str:
    """The headline reduced to lowercase words separated by single spaces."""
    return " ".join(_TOKEN.findall(prepared(title)))


def tokenize(title: str) -> list[str]:
    """The significant words of a headline, de-duplicated and bounded.

    Order is preserved so the result reads like the headline, which matters
    only for debugging; every consumer treats it as a set.
    """
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN.findall(prepared(title)):
        # Truncate first: two tokens differing only past character 64 are the
        # same string once cut, and checking `seen` before cutting would store
        # the duplicate and spend two of the token slots on it.
        token = match[:MAX_TOKEN_LENGTH]
        if len(token) < _MIN_TOKEN_LENGTH or token in STOPWORDS or token in seen:
            continue
        seen.add(token)
        tokens.append(token)
        if len(tokens) == MAX_TITLE_TOKENS:
            break
    return tokens


def token_weight(token: str) -> float:
    """How much a shared token counts as evidence of the same story."""
    return LOW_SIGNAL_WEIGHT if token in LOW_SIGNAL_WORDS else 1.0


def weighted_size(tokens: Collection[str]) -> float:
    return sum(token_weight(token) for token in tokens)


#: A version number: "1.90", "v2", "3.14.0". These are the most discriminative
#: tokens in technology headlines -- "Python 3.14" and "Python 3.13" are two
#: different events that share every other word -- so they are compared
#: separately rather than thrown into the bag with ordinary words.
#:
#: A version must be dotted or ``v``-prefixed. Accepting bare integers pulled
#: in date fragments: two different Node.js releases titled
#: "2026-08-03, Version 26.6.0" and "2026-08-03, Version 24.19.0" agreed on
#: "08" and were awarded the *agreement* bonus, scoring 0.976. The cost is
#: that "Postgres 19" carries no version signal, which only removes evidence
#: rather than inverting it.
_VERSION = re.compile(r"^v\d+(?:\.\d+)*$|^\d+(?:\.\d+)+$")
#: Tokens must agree on this many leading characters before it is worth asking
#: how similar they are.
_ALIAS_PREFIX = 4
#: ...but a prefix is not a bound, because the attacker picks the tokens: 32
#: tokens sharing four characters means 32x32 string diffs, for every
#: candidate, for every item. ``SequenceMatcher`` is also worst-case quadratic
#: on repetitive strings, so these two ceilings are what keep the cost flat.
#: Measured together they cut the adversarial case by ~55x while leaving
#: scores on real headlines byte-identical.
_ALIAS_COMPARE_LENGTH = 24
MAX_ALIAS_PROBES = 32
#: How alike two spellings must be to count as the same word. Calibrated so
#: "postgres"/"postgresql" (0.889) matches while "openssl"/"openssh" (0.857)
#: -- two different products -- does not. Note "node"/"node.js" is 0.727 and
#: does *not* match; lowering the threshold to catch it would cross 0.857.
ALIAS_RATIO = 0.88


def is_version(token: str) -> bool:
    return bool(_VERSION.match(token))


def normalize_version(token: str) -> str:
    """Reduce a version to its significant components.

    "1.90.0" and "1.90" name the same release; trailing zeroes are noise.
    """
    parts = token.removeprefix("v").split(".")
    while len(parts) > 1 and parts[-1] == "0":
        parts.pop()
    return ".".join(parts)


def versions_agree(left: set[str], right: set[str]) -> bool | None:
    """Whether two headlines refer to a compatible release.

    ``None`` means "no evidence": at least one side names no version.

    Only the *most specific* version on each side is compared. A headline can
    mention several numbers, and answering "yes" on the first pair that
    happens to line up lets an incidental match hide the real conflict.
    """
    if not left or not right:
        return None
    most_specific_left = _most_specific(left)
    most_specific_right = _most_specific(right)
    return any(
        one == other or one.startswith(f"{other}.") or other.startswith(f"{one}.")
        for one in most_specific_left
        for other in most_specific_right
    )


def _most_specific(versions: set[str]) -> set[str]:
    normalized = {normalize_version(token) for token in versions}
    depth = max(token.count(".") for token in normalized)
    return {token for token in normalized if token.count(".") == depth}


def alias_of(
    token: str, candidates: Collection[str], *, budget: int = MAX_ALIAS_PROBES
) -> str | None:
    """Find a differently-spelled form of ``token`` among ``candidates``.

    ``budget`` caps how many string diffs this may run, so a crafted headline
    cannot turn one comparison into thousands.
    """
    if len(token) < _ALIAS_PREFIX or budget <= 0:
        return None
    prefix = token[:_ALIAS_PREFIX]
    left = token[:_ALIAS_COMPARE_LENGTH]
    best: tuple[float, str] | None = None
    probes = 0
    for candidate in sorted(candidates):
        if not candidate.startswith(prefix) or is_version(candidate):
            continue
        probes += 1
        if probes > budget:
            break
        ratio = SequenceMatcher(None, left, candidate[:_ALIAS_COMPARE_LENGTH]).ratio()
        if ratio >= ALIAS_RATIO and (best is None or ratio > best[0]):
            best = (ratio, candidate)
    return best[1] if best else None
