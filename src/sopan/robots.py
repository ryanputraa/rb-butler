"""robots.txt as RFC 9309 describes it: longest match wins, ``*`` and ``$`` in paths, and the
fetch rules (a 4xx means crawl freely, a 5xx or network error means stay away for now).

The standard library's ``urllib.robotparser`` uses first-match order and no wildcards, which gets
real files wrong, so this is a small parser of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import quote, unquote

import httpx

#: RFC 9309 asks crawlers to parse at least 500 KiB.
MAX_ROBOTS_BYTES = 512 * 1024
DEFAULT_TTL = 24 * 3600.0
#: How long to stay away after a 5xx or network error before trying robots.txt again.
UNREACHABLE_TTL = 15 * 60.0


@dataclass(frozen=True)
class Rule:
    allow: bool
    pattern: str
    regex: re.Pattern[str]

    @classmethod
    def make(cls, allow: bool, pattern: str) -> Rule:
        return cls(allow, pattern, _compile(pattern))


@dataclass
class Group:
    agents: list[str] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    crawl_delay: float | None = None


def _normalise_path(path: str) -> str:
    # Compare paths in one encoding: decode, then encode everything but the reserved characters.
    return quote(unquote(path), safe="/?=&*$:@!',;+~%-._")


def _compile(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    if anchored:
        pattern = pattern[:-1]
    body = ".*".join(re.escape(part) for part in _normalise_path(pattern).split("*"))
    return re.compile(body + ("$" if anchored else ""))


class RobotsFile:
    """A parsed robots.txt. ``RobotsFile.allow_all()`` and ``disallow_all()`` stand in when the
    file is missing or unreachable."""

    def __init__(
        self, groups: list[Group] | None = None, sitemaps: list[str] | None = None, *, everything: bool | None = None
    ):
        self.groups = groups or []
        self.sitemaps = sitemaps or []
        self._everything = everything  # None: use the rules; True/False: blanket answer

    @classmethod
    def allow_all(cls) -> RobotsFile:
        return cls(everything=True)

    @classmethod
    def disallow_all(cls) -> RobotsFile:
        return cls(everything=False)

    @classmethod
    def parse(cls, text: str) -> RobotsFile:
        groups: list[Group] = []
        sitemaps: list[str] = []
        current: Group | None = None
        last_was_agent = False
        for raw in text.lstrip("﻿").splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (s.strip() for s in line.split(":", 1))
            key = key.lower()
            if key in ("user-agent", "useragent", "user agent"):
                if current is None or not last_was_agent:
                    current = Group()
                    groups.append(current)
                current.agents.append(value.lower())
                last_was_agent = True
                continue
            last_was_agent = False
            if key == "sitemap":
                if value:
                    sitemaps.append(value)
            elif current is None:
                continue  # rules before any user-agent line belong to nobody
            elif key in ("allow", "disallow"):
                if value:  # an empty Disallow means "nothing is disallowed"
                    current.rules.append(Rule.make(key == "allow", value))
            elif key == "crawl-delay":
                with contextlib.suppress(ValueError):
                    current.crawl_delay = max(0.0, float(value))
        return cls(groups, sitemaps)

    def _groups_for(self, agent: str) -> list[Group]:
        token = product_token(agent)
        mine = [g for g in self.groups if token in g.agents]
        return mine or [g for g in self.groups if "*" in g.agents]

    def can_fetch(self, agent: str, path: str) -> bool:
        """Whether ``agent`` may fetch ``path`` (the path and query of a URL)."""
        if self._everything is not None:
            return self._everything
        if path.split("?", 1)[0] == "/robots.txt":
            return True
        target = _normalise_path(path or "/")
        best: Rule | None = None
        for group in self._groups_for(agent):
            for rule in group.rules:
                if rule.regex.match(target):
                    longer = best is None or len(rule.pattern) > len(best.pattern)
                    tie_allow = best is not None and len(rule.pattern) == len(best.pattern) and rule.allow
                    if longer or tie_allow:
                        best = rule
        return best is None or best.allow

    def crawl_delay(self, agent: str) -> float | None:
        delays = [g.crawl_delay for g in self._groups_for(agent) if g.crawl_delay is not None]
        return max(delays) if delays else None


def product_token(agent: str) -> str:
    """``"sopan/0.1 (+https://...)"`` -> ``"sopan"``: the part robots.txt groups match on."""
    match = re.match(r"[A-Za-z_-]+", agent.strip())
    return match.group(0).lower() if match else agent.strip().lower()


class RobotsCache:
    """Fetches and caches robots.txt per origin, one fetch at a time per origin."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        user_agent: str,
        *,
        ttl: float = DEFAULT_TTL,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client = client
        self.user_agent = user_agent
        self.ttl = ttl
        self.clock = clock
        self._cache: dict[str, tuple[float, RobotsFile]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, origin: str) -> RobotsFile:
        lock = self._locks.setdefault(origin, asyncio.Lock())
        async with lock:
            cached = self._cache.get(origin)
            if cached and cached[0] > self.clock():
                return cached[1]
            robots, ttl = await self._fetch(origin)
            self._cache[origin] = (self.clock() + ttl, robots)
            return robots

    async def _fetch(self, origin: str) -> tuple[RobotsFile, float]:
        url = origin + "/robots.txt"
        try:
            # RFC 9309 says to follow at least five redirects.
            async with self.client.stream(
                "GET", url, headers={"User-Agent": self.user_agent}, follow_redirects=True
            ) as response:
                if 400 <= response.status_code < 500:
                    return RobotsFile.allow_all(), self.ttl
                if response.status_code >= 500 or response.status_code < 200 or response.status_code >= 300:
                    return RobotsFile.disallow_all(), UNREACHABLE_TTL
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) >= MAX_ROBOTS_BYTES:
                        break
        except (httpx.HTTPError, httpx.InvalidURL):
            return RobotsFile.disallow_all(), UNREACHABLE_TTL
        text = bytes(body[:MAX_ROBOTS_BYTES]).decode("utf-8", errors="replace")
        return RobotsFile.parse(text), self.ttl
