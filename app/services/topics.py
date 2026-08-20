"""Bounded, explainable topic classification without a language model.

The classifier is deliberately a small rule table. A topic can be extended by
adding aliases or phrases, and every decision can be explained by the terms
that matched. Title terms count more than body terms because headlines are the
part publishers deliberately make specific.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.tokenization import fingerprint, tokenize

MAX_CLASSIFICATION_CONTENT = 500


@dataclass(frozen=True, slots=True)
class TopicRule:
    slug: str
    name: str
    description: str
    keywords: frozenset[str]
    phrases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TopicMatch:
    slug: str
    confidence: float
    evidence: tuple[str, ...]


TOPIC_RULES: tuple[TopicRule, ...] = (
    TopicRule(
        "artificial-intelligence",
        "Artificial Intelligence",
        "Machine learning, generative AI, models and AI products.",
        frozenset(
            {
                "ai",
                "chatgpt",
                "claude",
                "deepseek",
                "gemini",
                "huggingface",
                "llm",
                "machine-learning",
                "ollama",
                "openai",
                "pytorch",
                "tensorflow",
                "transformer",
            }
        ),
        ("artificial intelligence", "machine learning", "neural network", "large language model"),
    ),
    TopicRule(
        "cybersecurity",
        "Cybersecurity",
        "Vulnerabilities, attacks, defenses, identity and software security.",
        frozenset(
            {
                "authentication",
                "breach",
                "cve",
                "cybersecurity",
                "exploit",
                "malware",
                "openssl",
                "ransomware",
                "security",
                "vulnerability",
                "zeroday",
            }
        ),
        ("zero day", "zero-day", "supply chain attack", "remote code execution"),
    ),
    TopicRule(
        "programming",
        "Programming",
        "Programming languages, frameworks, runtimes and developer tooling.",
        frozenset(
            {
                "compiler",
                "deno",
                "django",
                "golang",
                "java",
                "javascript",
                "node.js",
                "npm",
                "programming",
                "python",
                "react",
                "rust",
                "spring",
                "typescript",
            }
        ),
        ("developer tools", "programming language", "software development"),
    ),
    TopicRule(
        "cloud",
        "Cloud",
        "Cloud platforms, containers, orchestration and infrastructure tooling.",
        frozenset(
            {
                "aws",
                "azure",
                "cloud",
                "container",
                "docker",
                "gcp",
                "kubernetes",
                "serverless",
                "terraform",
            }
        ),
        ("google cloud", "cloud native"),
    ),
    TopicRule(
        "linux",
        "Linux",
        "The Linux kernel, distributions and Linux system software.",
        frozenset(
            {"debian", "fedora", "kernel", "linux", "phoronix", "systemd", "ubuntu"}
        ),
        ("linux kernel",),
    ),
    TopicRule(
        "hardware",
        "Hardware",
        "Processors, accelerators, devices and semiconductor technology.",
        frozenset(
            {
                "amd",
                "apple-silicon",
                "arm",
                "chip",
                "cpu",
                "gpu",
                "hardware",
                "intel",
                "nvidia",
                "semiconductor",
            }
        ),
        ("apple silicon",),
    ),
    TopicRule(
        "open-source",
        "Open Source",
        "Open-source projects, communities, licenses and maintainership.",
        frozenset({"foss", "github", "gitlab", "maintainer", "opensource"}),
        ("open source", "open-source"),
    ),
    TopicRule(
        "science",
        "Science",
        "Scientific computing, research, space and emerging science.",
        frozenset({"arxiv", "nasa", "paper", "quantum", "research", "science", "space"}),
        ("scientific computing", "research paper"),
    ),
    TopicRule(
        "startups",
        "Startups",
        "Startups, venture funding, acquisitions and technology businesses.",
        frozenset(
            {"acquisition", "funding", "ipo", "startup", "startups", "venture"}
        ),
        ("series a", "series b", "seed round", "venture capital"),
    ),
)


def classify_topics(title: str, content: str | None = None) -> list[TopicMatch]:
    """Return every matching topic, strongest first.

    All derived text is capped before rule evaluation. A remote publisher can
    therefore make classification less accurate with a huge body, but cannot
    make one item consume unbounded CPU.
    """
    title_tokens = frozenset(tokenize(title))
    body = (content or "")[:MAX_CLASSIFICATION_CONTENT]
    body_tokens = frozenset(tokenize(body))
    phrase_title = f" {fingerprint(title)} "
    phrase_body = f" {fingerprint(body)} "

    matches: list[TopicMatch] = []
    for rule in TOPIC_RULES:
        title_evidence = set(rule.keywords & title_tokens)
        body_evidence = set(rule.keywords & body_tokens)
        for phrase in rule.phrases:
            prepared_phrase = fingerprint(phrase)
            if f" {prepared_phrase} " in phrase_title:
                title_evidence.add(phrase)
            elif f" {prepared_phrase} " in phrase_body:
                body_evidence.add(phrase)

        if not title_evidence and not body_evidence:
            continue

        confidence = min(
            1.0,
            0.55 + 0.12 * len(title_evidence) + 0.05 * len(body_evidence),
        )
        evidence = tuple(sorted(title_evidence | body_evidence))
        matches.append(TopicMatch(rule.slug, round(confidence, 2), evidence))

    return sorted(matches, key=lambda match: (-match.confidence, match.slug))
