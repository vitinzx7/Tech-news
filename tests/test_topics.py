"""Pure topic-classification behaviour."""

from app.services.topics import TOPIC_RULES, classify_topics


def test_one_headline_can_have_multiple_topics() -> None:
    matches = classify_topics("OpenAI fixes critical CVE in Python SDK")

    assert {match.slug for match in matches} == {
        "artificial-intelligence",
        "cybersecurity",
        "programming",
    }


def test_phrases_and_title_terms_produce_explainable_evidence() -> None:
    matches = classify_topics("Cloud security startup raises a seed round")
    by_slug = {match.slug: match for match in matches}

    assert by_slug["startups"].evidence == ("seed round", "startup")
    assert by_slug["startups"].confidence > by_slug["cloud"].confidence


def test_short_keywords_do_not_match_inside_unrelated_words() -> None:
    assert classify_topics("Said and maintained") == []


def test_a_huge_body_has_bounded_and_deterministic_effect() -> None:
    content = "noise " * 100_000 + " ransomware"

    assert classify_topics("Python release", content) == classify_topics(
        "Python release", content
    )
    assert {match.slug for match in classify_topics("Python release", content)} == {
        "programming"
    }


def test_topic_catalogue_has_unique_slugs() -> None:
    slugs = [rule.slug for rule in TOPIC_RULES]

    assert len(slugs) == len(set(slugs)) == 9
