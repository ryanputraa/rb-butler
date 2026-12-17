"""robots.txt as RFC 9309 describes it: longest match wins, ``*`` and ``$`` in paths, and the
fetch rules (a 4xx means crawl freely, a 5xx or network error means stay away for now).

The standard library's ``urllib.robotparser`` uses first-match order and no wildcards, which gets
real files wrong, so this is a small parser of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin

import httpx

from .urls import QUERY_SAFE, normalize_percent_encoding

#: RFC 9309 asks crawlers to parse at least 500 KiB; anything after that is ignored.
MAX_ROBOTS_BYTES = 500 * 1024
#: RFC 9309: follow at least five consecutive redirects; after that the file counts as unavailable.
MAX_ROBOTS_REDIRECTS = 5
#: RFC 9309: don't use a cached copy for more than 24 hours.
DEFAULT_TTL = 24 * 3600.0
#: How long to stay away after a 5xx, a 429 or a network error before trying robots.txt again.
UNREACHABLE_TTL = 15 * 60.0

_REDIRECTS = {301, 302, 303, 307, 308}
_TOKEN = re.compile(r"[A-Za-z_-]+")


@dataclass(frozen=True)
class Rule:
    """One ``Allow`` or ``Disallow`` line: ``pattern`` in normalised form, ``line`` its line number."""

    allow: bool
    pattern: str
    line: int = 0

    def __str__(self) -> str:
        return f"{'Allow' if self.allow else 'Disallow'}: {self.pattern}"

    def matches(self, path: str) -> bool:
        """Whether ``path`` (already normalised) starts with this rule's pattern."""
        return _matches(self.pattern, path)


@dataclass
class Group:
    agents: list[str] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    crawl_delay: float | None = None


def _normalise_path(path: str) -> str:
    # Robots paths and URL paths are compared in one encoding (RFC 9309 section 2.2.2): escapes of
    # unreserved characters decoded, reserved characters left as they were written, escaped or not.
    return normalize_percent_encoding(path, QUERY_SAFE)


def _matches(pattern: str, path: str) -> bool:
    """Whether ``path`` starts with ``pattern``, where ``*`` matches any run of characters and a
    final ``$`` anchors the end. Linear in the size of both, so a hostile file can't stall us."""
    positions = [0]  # offsets in ``path`` where the pattern read so far can end, ascending
    end = len(path)
    for i, ch in enumerate(pattern):
        if ch == "$" and i == len(pattern) - 1:
            return positions[-1] == end
        if ch == "*":
            positions = list(range(positions[0], end + 1))
            continue
        positions = [p + 1 for p in positions if p < end and path[p] == ch]
        if not positions:
            return False
    return True


def _agent_name(value: str) -> str | None:
    """The product token a ``User-agent`` line names (``Butler/1.0 (+info)`` -> ``butler``, ``*``
    -> ``*``), or None when it names nothing usable."""
    if value == "*" or (value.startswith("*") and value[1:2].isspace()):
        return "*"
    match = _TOKEN.match(value)
    return match.group(0).lower() if match else None


def product_token(agent: str) -> str:
    """``"butler/0.1 (+https://...)"`` -> ``"butler"``: the part robots.txt groups match on."""
    match = _TOKEN.match(agent.strip())
    return match.group(0).lower() if match else agent.strip().lower()


class RobotsFile:
    """A parsed robots.txt.

    ``RobotsFile.allow_all()`` stands in when the file is missing (a 4xx) and
    ``RobotsFile.disallow_all()`` when it can't be reached (a 5xx, 429 or network error);
    ``reason`` says why.
    """

    def __init__(
        self,
        groups: list[Group] | None = None,
        sitemaps: list[str] | None = None,
        *,
        everything: bool | None = None,
        reason: str | None = None,
    ):
        self.groups = groups or []
        self.sitemaps = sitemaps or []
        self._everything = everything  # None: use the rules; True/False: blanket answer
        self.reason = reason

    @classmethod
    def allow_all(cls, reason: str | None = None) -> RobotsFile:
        return cls(everything=True, reason=reason)

    @classmethod
    def disallow_all(cls, reason: str | None = None) -> RobotsFile:
        return cls(everything=False, reason=reason)

    @property
    def unreachable(self) -> bool:
        """True when the file couldn't be fetched, so the whole origin is off limits for now."""
        return self._everything is False

    @classmethod
    def parse(cls, text: str) -> RobotsFile:
        groups: list[Group] = []
        sitemaps: list[str] = []
        current: Group | None = None
        in_agents = False  # True while reading the User-agent lines that open a group
        for number, raw in enumerate(text.lstrip("﻿").splitlines(), 1):
            key, colon, value = raw.split("#", 1)[0].partition(":")
            if not colon:
                continue
            key = key.strip().lower()
            value = value.strip()
            if key in ("user-agent", "useragent", "user agent"):
                if current is None or not in_agents:
                    current = Group()
                    groups.append(current)
                    in_agents = True
                name = _agent_name(value)
                if name:
                    current.agents.append(name)
            elif key == "sitemap":
                # Sitemap lines stand outside groups, so they don't end a run of User-agent lines.
                if value:
                    sitemaps.append(value)
            elif current is None:
                continue  # rules before any user-agent line belong to nobody
            elif key in ("allow", "disallow"):
                in_agents = False
                if value:  # an empty Disallow means "nothing is disallowed"
                    current.rules.append(Rule(key == "allow", _normalise_path(value), number))
            elif key == "crawl-delay":
                in_agents = False
                with contextlib.suppress(ValueError):
                    delay = float(value)
                    if math.isfinite(delay) and delay >= 0:
                        current.crawl_delay = delay
        return cls(groups, sitemaps)

    def _groups_for(self, agent: str) -> list[Group]:
        # Every group naming our product token applies, merged; only if none does, the * groups.
        token = product_token(agent)
        mine = [g for g in self.groups if token in g.agents]
        return mine or [g for g in self.groups if "*" in g.agents]

    def decide(self, agent: str, path: str) -> Rule | None:
        """The rule that decides whether ``agent`` may fetch ``path``, or None if no rule matches.

        The longest matching pattern wins; between an Allow and a Disallow of the same length,
        Allow wins.
        """
        target = _normalise_path(path or "/")
        best: Rule | None = None
        for group in self._groups_for(agent):
            for rule in group.rules:
                if not rule.matches(target):
                    continue
                if (
                    best is None
                    or len(rule.pattern) > len(best.pattern)
                    or (len(rule.pattern) == len(best.pattern) and rule.allow and not best.allow)
                ):
                    best = rule
        return best

    def can_fetch(self, agent: str, path: str) -> bool:
        """Whether ``agent`` may fetch ``path`` (the path and query of a URL)."""
        if self._everything is not None:
            return self._everything
        if path.split("?", 1)[0] == "/robots.txt":
            return True
        best = self.decide(agent, path)
        return best is None or best.allow

    def crawl_delay(self, agent: str) -> float | None:
        delays = [g.crawl_delay for g in self._groups_for(agent) if g.crawl_delay is not None]
        return max(delays) if delays else None


class RobotsCache:
    """Fetches and caches robots.txt per origin, one fetch at a time per origin."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        user_agent: str,
        *,
        ttl: float = DEFAULT_TTL,
        unreachable_ttl: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client = client
        self.user_agent = user_agent
        self.ttl = ttl
        self.unreachable_ttl = UNREACHABLE_TTL if unreachable_ttl is None else unreachable_ttl
        self.clock = clock
        self._cache: dict[str, tuple[float, RobotsFile]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def fetching(self) -> set[str]:
        """Origins whose robots.txt is being fetched right now."""
        return {origin for origin, lock in self._locks.items() if lock.locked()}

    def cached(self, origin: str) -> RobotsFile | None:
        """The cached file for ``origin`` while it is fresh, without fetching."""
        entry = self._cache.get(origin)
        return entry[1] if entry and entry[0] > self.clock() else None

    def expires_in(self, origin: str) -> float:
        """Seconds until robots.txt for ``origin`` will be fetched again (0 if it isn't cached)."""
        entry = self._cache.get(origin)
        return max(0.0, entry[0] - self.clock()) if entry else 0.0

    async def get(self, origin: str) -> RobotsFile:
        lock = self._locks.setdefault(origin, asyncio.Lock())
        async with lock:
            cached = self.cached(origin)
            if cached is not None:
                return cached
            robots = await self._fetch(origin)
            ttl = self.unreachable_ttl if robots.unreachable else self.ttl
            self._cache[origin] = (self.clock() + ttl, robots)
            return robots

    async def _fetch(self, origin: str) -> RobotsFile:
        url = origin + "/robots.txt"
        try:
            for _ in range(MAX_ROBOTS_REDIRECTS + 1):
                async with self.client.stream(
                    "GET", url, headers={"User-Agent": self.user_agent}, follow_redirects=False
                ) as response:
                    status = response.status_code
                    location = response.headers.get("location")
                    if status in _REDIRECTS and location:
                        # The rules at the end of the chain apply to the origin we started from.
                        url = urljoin(url, location)
                        continue
                    if status == 429 or status >= 500:
                        return RobotsFile.disallow_all(f"robots.txt answered HTTP {status}")
                    if 400 <= status < 500:
                        return RobotsFile.allow_all(f"robots.txt answered HTTP {status}")
                    if not 200 <= status < 300:
                        return RobotsFile.disallow_all(f"robots.txt answered HTTP {status}")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_ROBOTS_BYTES:
                            break
                    return RobotsFile.parse(_decode(bytes(body)))
            return RobotsFile.allow_all(f"robots.txt redirected more than {MAX_ROBOTS_REDIRECTS} times")
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            return RobotsFile.disallow_all(f"robots.txt unreachable ({type(e).__name__})")


def _decode(body: bytes) -> str:
    if len(body) > MAX_ROBOTS_BYTES:
        # Past the limit keep whole lines only: half a rule ("Allow: /" cut from "Allow: /public")
        # could say something the file never said.
        body = body[:MAX_ROBOTS_BYTES]
        body = body[: body.rfind(b"\n") + 1]
    return body.decode("utf-8", errors="replace")
