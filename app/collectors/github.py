"""GitHub, restricted to the one signal that is unambiguously an event.

Ingesting "GitHub activity" in general is neither possible nor useful on a
60-requests-per-hour budget. Releases are: a release is a dated, titled,
deliberate announcement by the maintainers, which is exactly the shape of a
technology story. One request per watched repository per poll.

The token is optional. Without it the quota is 60 requests/hour, which a
handful of repositories on a 30-minute interval fits inside; with it, 5000.
"""

from __future__ import annotations

import logging
from typing import Any

from app.collectors.base import Collector, parse_iso_timestamp
from app.core.text import first_line, strip_html
from app.domain.enums import ItemType
from app.domain.limits import MAX_TITLE_LENGTH
from app.domain.models import RawItem

logger = logging.getLogger(__name__)

API_ROOT = "https://api.github.com"
DEFAULT_RELEASES_PER_REPO = 3
MAX_RELEASES_PER_REPO = 20
MAX_REPOSITORIES = 50


class GitHubCollector(Collector):
    name = "github"

    async def collect(self) -> list[RawItem]:
        repositories = self.config_list("repositories")[:MAX_REPOSITORIES]
        if not repositories:
            logger.warning("github_source_has_no_repositories", extra={"source": self.source.slug})
            return []
        per_repo = self.config_int(
            "releases_per_repo", DEFAULT_RELEASES_PER_REPO, maximum=MAX_RELEASES_PER_REPO
        )

        valid = []
        for repository in repositories:
            if _is_valid_repository(repository):
                valid.append(repository)
            else:
                logger.warning(
                    "github_invalid_repository",
                    extra={"source": self.source.slug, "repository": repository[:120]},
                )
        if not valid:
            return []

        # One renamed or deleted repository must not cost the other seven.
        return await self.collect_targets(
            valid, lambda repository: self._collect_releases(repository, per_repo)
        )

    async def _collect_releases(self, repository: str, per_repo: int) -> list[RawItem]:
        payload = await self.fetch_json(
            f"{API_ROOT}/repos/{repository}/releases",
            params={"per_page": per_repo},
            headers=self._headers(),
        )
        if not isinstance(payload, list):
            logger.warning(
                "github_releases_not_a_list",
                extra={"source": self.source.slug, "repository": repository},
            )
            return []

        items = []
        for release in payload:
            item = self._to_raw_item(repository, release)
            if item is not None:
                items.append(item)
        return items

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = self.settings.github_token
        if token is not None:
            headers["Authorization"] = f"Bearer {token.get_secret_value()}"
        return headers

    def _to_raw_item(self, repository: str, release: Any) -> RawItem | None:
        if not isinstance(release, dict) or release.get("draft"):
            return None
        release_id = release.get("id")
        if not isinstance(release_id, int):
            return None

        tag = release.get("tag_name")
        name = release.get("name")
        label = name if isinstance(name, str) and name.strip() else tag
        if not isinstance(label, str):
            return None

        url = release.get("html_url")
        return RawItem(
            source_id=self.source.id,
            external_id=f"{repository}@{release_id}",
            item_type=ItemType.RELEASE,
            title=first_line(f"{repository} {label}", MAX_TITLE_LENGTH),
            # Release bodies are Markdown and accept raw HTML.
            content=strip_html(release.get("body")),
            author=_login(release.get("author")),
            url=url if isinstance(url, str) else f"https://github.com/{repository}/releases",
            published_at=parse_iso_timestamp(
                release.get("published_at") or release.get("created_at")
            ),
            raw_metadata={
                "repository": repository,
                "tag": tag,
                "prerelease": bool(release.get("prerelease")),
            },
        )


def _is_valid_repository(value: str) -> bool:
    """``owner/name`` only.

    The value is interpolated into a request path, so a value containing
    ``..`` or a slash of its own could reach a different API endpoint than the
    one intended.
    """
    parts = value.split("/")
    if len(parts) != 2:
        return False
    return all(
        part and not part.startswith(".") and all(c.isalnum() or c in "-._" for c in part)
        for part in parts
    )


def _login(author: object) -> str | None:
    if isinstance(author, dict):
        login = author.get("login")
        if isinstance(login, str):
            return login
    return None
