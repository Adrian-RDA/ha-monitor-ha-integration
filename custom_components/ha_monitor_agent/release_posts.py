"""Breaking changes of Home Assistant Core that concern this installation.

The release post on home-assistant.io is the only complete list. Its source is public
on GitHub and names the affected integrations by link. It is compared here, so the
list of used integrations never leaves Home Assistant, except for the matches.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import re
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.loader import async_get_integration_descriptions
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

SOURCE = (
    "https://raw.githubusercontent.com/home-assistant/home-assistant.io/current/source"
)
MAX_MONTHS = 6
MAX_AFFECTED = 50
MAX_TITLE = 120
# The changelog links to the post within its first lines and is large.
MAX_CHANGELOG_BYTES = 16_384
MAX_POST_BYTES = 2_097_152
TIMEOUT = aiohttp.ClientTimeout(total=30)
# Posts are still corrected after the release.
REFRESH = timedelta(days=1)
RETRY = timedelta(hours=1)

_MONTH = re.compile(r"([0-9]{4})\.([0-9]{1,2})\.[0-9]+")
_POST = re.compile(r"/blog/([0-9]{4})/([0-9]{2})/([0-9]{2})/(release-[0-9]+)/")
_SECTION = re.compile(
    r"^## Backward-incompatible changes[ \t]*$(.*?)(?=^## |\Z)", re.M | re.S
)
_ENTRY = re.compile(r'{% details "([^"\n]+)" %}(.*?){% enddetails %}', re.S)
_DOMAIN = re.compile(r"/integrations/([a-z0-9_]+)")


@dataclass(frozen=True, slots=True)
class BreakingChange:
    """One entry of a release post."""

    title: str
    domains: frozenset[str]


@dataclass(slots=True)
class _Post:
    changes: list[BreakingChange] | None
    check_again: datetime


def months_between(installed: str | None, target: str | None) -> list[str] | None:
    """Releases on the way, e.g. 2026.11.3 to 2027.1.0: 2026.12 and 2027.1."""
    old, new = (_MONTH.fullmatch(value or "") for value in (installed, target))
    if old is None or new is None:
        return None
    first, last = (int(m[1]) * 12 + int(m[2]) - 1 for m in (old, new))
    if not 0 < last - first <= MAX_MONTHS:
        return None
    return [f"{n // 12}.{n % 12 + 1}" for n in range(first + 1, last + 1)]


def parse_post(text: str) -> list[BreakingChange] | None:
    """Return None unless the whole list was understood."""
    if (section := _SECTION.search(text)) is None:
        return None
    changes = [
        BreakingChange(
            " ".join(title.split())[:MAX_TITLE], frozenset(_DOMAIN.findall(body))
        )
        for title, body in _ENTRY.findall(section[1])
    ]
    if not changes or len(changes) != section[1].count("{% details"):
        return None
    return changes


def _names(entries: dict[str, Any], result: dict[str, str]) -> dict[str, str]:
    """Map names to domains, including the integrations below a brand."""
    for domain, entry in entries.items():
        if "integrations" in entry:
            _names(entry["integrations"], result)
        elif entry.get("name"):
            result[entry["name"].casefold()] = domain
    return result


class ReleasePosts:
    """Reads each post once a day at most, and only while an update is waiting."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._posts: dict[str, _Post] = {}
        self._domains: dict[str, str] | None = None

    async def async_read(self, months: list[str]) -> None:
        """Load what is missing. Failures leave the month unknown."""
        now = dt_util.utcnow()
        self._posts = {m: post for m, post in self._posts.items() if m in months}
        for month in months:
            post = self._posts.get(month)
            if post is not None and now < post.check_again:
                continue
            try:
                changes = await self._async_load(month)
            except (aiohttp.ClientError, TimeoutError, UnicodeDecodeError) as err:
                _LOGGER.debug("Release post not available: %s", type(err).__name__)
                changes = None
            if changes is not None:
                self._posts[month] = _Post(changes, now + REFRESH)
            else:
                known = post.changes if post else None
                self._posts[month] = _Post(known, now + RETRY)
        if self._domains is None:
            integrations = await async_get_integration_descriptions(self.hass)
            self._domains = {}
            for source in (integrations["core"], integrations["custom"]):
                for kind in ("integration", "helper"):
                    _names(source[kind], self._domains)

    async def _async_load(self, month: str) -> list[BreakingChange] | None:
        changelog = await self._async_text(
            f"{SOURCE}/changelogs/core-{month}.markdown", MAX_CHANGELOG_BYTES, True
        )
        if changelog is None or (link := _POST.search(changelog)) is None:
            return None
        text = await self._async_text(
            f"{SOURCE}/_posts/{'-'.join(link.groups())}.markdown", MAX_POST_BYTES, False
        )
        return None if text is None else parse_post(text)

    async def _async_text(self, url: str, limit: int, cut: bool) -> str | None:
        """Read at most limit bytes. Without cut, a longer document is not usable."""
        async with async_get_clientsession(self.hass).get(
            url, timeout=TIMEOUT, allow_redirects=False
        ) as response:
            if response.status != 200:
                return None
            data = b""
            async for chunk in response.content.iter_chunked(65_536):
                data += chunk
                if len(data) > limit:
                    if not cut:
                        return None
                    break
        return data[:limit].decode(errors="ignore" if cut else "strict")

    def affected(self, months: list[str]) -> list[dict[str, Any]] | None:
        """Entries about used integrations and about everybody. None if unknown."""
        used = {domain for domain in self.hass.config.components if "." not in domain}
        used |= {entry.domain for entry in self.hass.config_entries.async_entries()}
        result = []
        for month in months:
            post = self._posts.get(month)
            if post is None or post.changes is None:
                return None
            for change in post.changes:
                domains = change.domains
                if not domains and (
                    domain := (self._domains or {}).get(change.title.casefold())
                ):
                    domains = {domain}
                if not domains or domains & used:
                    result.append(
                        {
                            "version": month,
                            "title": change.title,
                            # Names no integration, so it may concern every installation.
                            "general": not domains,
                        }
                    )
        return result[:MAX_AFFECTED]
