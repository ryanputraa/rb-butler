"""The crawler: a pool of workers pulling from the frontier, paced per host, checked against robots.txt."""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import inspect
import logging
import random
import re
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from . import __version__
from .frontier import Entry, Frontier
from .html import HtmlDoc, parse_html
from .politeness import HostGate
from .robots import RobotsCache, product_token
from .urls import host_matches, normalize, origin, path_and_query

log = logging.getLogger("sopan")

DEFAULT_USER_AGENT = f"sopan/{__version__} (+https://github.com/ryanputraa/sopan)"
REDIRECTS = {301, 302, 303, 307, 308}
#: Never wait longer than this for one host, whatever Crawl-delay or Retry-After say.
MAX_WAIT = 3600.0


@dataclass(frozen=True)
class Follow:
    """Yield this from a handler to queue a URL (relative URLs resolve against the page)."""

    url: str
    priority: int = 0


@dataclass
class Page:
    """A fetched response, as handlers see it."""

    url: str
    final_url: str
    status: int
    headers: httpx.Headers
    content: bytes
    depth: int
    truncated: bool = False
    _agent_token: str = ""
    _html: HtmlDoc | None = field(default=None, repr=False)

    @property
    def content_type(self) -> str:
        value: str = self.headers.get("content-type", "")
        return value.split(";", 1)[0].strip().lower()

    @property
    def is_html(self) -> bool:
        return self.content_type in ("text/html", "application/xhtml+xml")

    @property
    def text(self) -> str:
        charset = "utf-8"
        match = re.search(r"charset=([\w-]+)", self.headers.get("content-type", ""), re.I)
        if match:
            charset = match.group(1)
        try:
            return self.content.decode(charset, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    @property
    def html(self) -> HtmlDoc:
        if self._html is None:
            self._html = parse_html(self.text if self.is_html else "", self.final_url, self._agent_token)
        return self._html

    def json(self) -> Any:
        import json

        return json.loads(self.content)


Handler = Callable[[Page], Any]


@dataclass
class CrawlStats:
    fetched: int = 0
    items: int = 0
    statuses: Counter[int] = field(default_factory=Counter)
    blocked_by_robots: int = 0
    out_of_scope: int = 0
    errors: int = 0
    elapsed: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "fetched": self.fetched,
            "items": self.items,
            "statuses": dict(sorted(self.statuses.items())),
            "blocked_by_robots": self.blocked_by_robots,
            "out_of_scope": self.out_of_scope,
            "errors": self.errors,
            "elapsed": round(self.elapsed, 3),
        }


class Crawler:
    """A polite crawler.

    ``seeds`` start the crawl. Links on HTML pages inside the allowed domains are followed (turn
    that off with ``follow_links=False`` and yield :class:`Follow` from handlers instead). Routes
    registered with :meth:`route` see each successful page and yield items (dicts) or Follows.
    """

    def __init__(
        self,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        allowed_domains: Iterable[str] | None = None,
        include: Iterable[str] = (),
        exclude: Iterable[str] = (),
        max_depth: int | None = None,
        max_pages: int | None = None,
        follow_links: bool = True,
        obey_nofollow: bool = True,
        concurrency: int = 8,
        per_host: int = 1,
        delay: float = 1.0,
        timeout: float = 20.0,
        max_bytes: int = 10 * 1024 * 1024,
        max_retries: int = 2,
        backoff: float = 5.0,
        state: str | Path | Frontier | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not user_agent.strip():
            raise ValueError("a crawler should say who it is: set user_agent")
        self.user_agent = user_agent
        self.agent_token = product_token(user_agent)
        self.allowed_domains = frozenset(d.lower().lstrip(".") for d in allowed_domains) if allowed_domains else None
        self.include = [re.compile(p) for p in include]
        self.exclude = [re.compile(p) for p in exclude]
        self.max_depth = max_depth
        self.max_pages = max_pages
        self.follow_links = follow_links
        self.obey_nofollow = obey_nofollow
        self.concurrency = max(1, concurrency)
        self.delay = max(0.0, delay)
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_retries = max_retries
        self.backoff = backoff
        self.transport = transport
        self.gate = HostGate(per_host=per_host)
        if isinstance(state, Frontier):
            self.frontier = state
        else:
            self.frontier = Frontier(state or ":memory:")
        self.stats = CrawlStats()
        self._routes: list[tuple[re.Pattern[str] | None, Handler]] = []
        self._item_sinks: list[Callable[[dict[str, Any]], Any]] = []
        self._page_sinks: list[Callable[[Page], Any]] = []
        self._domains_from_seeds: set[str] = set()

    # -- registration --------------------------------------------------------------------------

    def route(self, pattern: str | None = None) -> Callable[[Handler], Handler]:
        """Register a handler for pages whose URL matches ``pattern`` (a regex; None matches all)."""

        def register(fn: Handler) -> Handler:
            self._routes.append((re.compile(pattern) if pattern else None, fn))
            return fn

        return register

    def on_item(self, fn: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
        self._item_sinks.append(fn)
        return fn

    def on_page(self, fn: Callable[[Page], Any]) -> Callable[[Page], Any]:
        """Called for every fetched page, whatever its status: for logs, audits and reports."""
        self._page_sinks.append(fn)
        return fn

    # -- scope ---------------------------------------------------------------------------------

    def in_scope(self, url: str, depth: int) -> bool:
        if self.max_depth is not None and depth > self.max_depth:
            return False
        host = httpx.URL(url).host
        domains = self.allowed_domains or frozenset(self._domains_from_seeds)
        if domains and not host_matches(host, domains):
            return False
        if self.include and not any(p.search(url) for p in self.include):
            return False
        return not any(p.search(url) for p in self.exclude)

    def enqueue(
        self, url: str, depth: int, *, base: str | None = None, priority: int = 0, parent: str | None = None
    ) -> bool:
        target = normalize(url, base)
        if target is None:
            return False
        if not self.in_scope(target, depth):
            self.stats.out_of_scope += 1
            return False
        return self.frontier.add(target, depth, priority=priority, parent=parent)

    # -- running -------------------------------------------------------------------------------

    async def run(self, seeds: Iterable[str] = ()) -> CrawlStats:
        started = time.monotonic()
        resumed = self.frontier.resume()
        if resumed:
            log.info("resuming: %d URLs were in progress", resumed)
        for seed in seeds:
            normal = normalize(seed)
            if normal is None:
                raise ValueError(f"not an http(s) URL: {seed}")
            self._domains_from_seeds.add(httpx.URL(normal).host)
            if self.in_scope(normal, 0):
                self.frontier.add(normal, 0, priority=1)
        limits = httpx.Limits(max_connections=self.concurrency * 2, max_keepalive_connections=self.concurrency)
        async with httpx.AsyncClient(
            transport=self.transport,
            timeout=self.timeout,
            limits=limits,
            headers={"User-Agent": self.user_agent, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
            follow_redirects=False,
        ) as client:
            self._client = client
            self._robots = RobotsCache(client, self.user_agent)
            self._inflight = 0
            self._claimed = 0
            self._wake = asyncio.Event()
            self._stop = False
            workers = [asyncio.create_task(self._worker(i)) for i in range(self.concurrency)]
            try:
                await asyncio.gather(*workers)
            finally:
                for w in workers:
                    w.cancel()
        self.stats.elapsed = time.monotonic() - started
        return self.stats

    def stop(self) -> None:
        """Finish the pages in flight and return from :meth:`run`; the frontier keeps the rest."""
        self._stop = True
        self._wake.set()

    async def _worker(self, n: int) -> None:
        while not self._stop:
            if self.max_pages is not None and self._claimed >= self.max_pages:
                break
            entry = self.frontier.claim(self.gate.busy())
            if entry is None:
                if self._inflight == 0 and self.frontier.pending() == 0:
                    self._stop = True
                    self._wake.set()
                    break
                await self._idle()
                continue
            self._claimed += 1
            self._inflight += 1
            try:
                await self._visit(entry)
            except Exception as e:  # a bug in a handler shouldn't kill the crawl
                log.exception("error on %s", entry.url)
                self.stats.errors += 1
                self.frontier.fail(entry.url, f"{type(e).__name__}: {e}")
            finally:
                self._inflight -= 1
                self._wake.set()

    async def _idle(self) -> None:
        """Wait until something might be claimable: a page finished, a retry or a host came free."""
        candidates = [t for t in (self.frontier.next_ready_at(),) if t is not None]
        wait = 1.0
        if candidates:
            wait = min(wait, max(0.0, candidates[0] - time.time()))
        busy = [self.gate.ready_at(o) - time.monotonic() for o in self.gate.busy()]
        if busy:
            wait = min(wait, max(0.0, min(busy)))
        self._wake.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), timeout=max(wait, 0.005))

    async def _visit(self, entry: Entry) -> None:
        url = entry.url
        home = origin(url)
        robots = await self._robots.get(home)
        if not robots.can_fetch(self.user_agent, path_and_query(url)):
            self.stats.blocked_by_robots += 1
            self.frontier.skip(url, "robots.txt")
            return
        delay = self.delay
        crawl_delay = robots.crawl_delay(self.user_agent)
        if crawl_delay is not None:
            delay = max(delay, min(crawl_delay, MAX_WAIT))

        async with self.gate.slot(home, delay):
            try:
                page = await self._fetch(url, entry.depth)
            except httpx.HTTPError as e:
                self._retry_or_fail(entry, f"{type(e).__name__}: {e}".rstrip(": "), None)
                return
        self.stats.fetched += 1
        self.stats.statuses[page.status] += 1
        for sink in self._page_sinks:
            await _maybe_await(sink(page))

        if page.status in REDIRECTS:
            location = page.headers.get("location")
            self.frontier.done(url, page.status, f"redirect to {location}")
            if location:
                # The target goes through the same scope and robots checks as any other URL.
                self.enqueue(location, entry.depth, base=url, priority=entry.priority, parent=url)
            return
        if page.status in (429, 503):
            wait = retry_after(page.headers.get("retry-after"), default=self.backoff * 2 ** (entry.attempts - 1))
            self.gate.back_off(home, wait)
            self._retry_or_fail(entry, f"HTTP {page.status}", page.status, wait)
            return
        if page.status >= 500:
            self._retry_or_fail(entry, f"HTTP {page.status}", page.status)
            return
        if page.status >= 400:
            self.frontier.done(url, page.status, f"HTTP {page.status}")
            return

        self.gate.forgive(home)
        self.frontier.done(url, page.status, "truncated" if page.truncated else None)
        follow_page = self.follow_links and page.is_html and not (self.obey_nofollow and _nofollow(page))
        if follow_page:
            for link in page.html.links:
                if self.obey_nofollow and link.nofollow:
                    continue
                self.enqueue(link.url, entry.depth + 1, parent=url)
        await self._dispatch(page, entry)

    async def _fetch(self, url: str, depth: int) -> Page:
        async with self._client.stream("GET", url) as response:
            body = bytearray()
            truncated = False
            if response.status_code < 300:
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > self.max_bytes:
                        truncated = True
                        del body[self.max_bytes :]
                        break
            return Page(
                url=url,
                final_url=str(response.url),
                status=response.status_code,
                headers=response.headers,
                content=bytes(body),
                depth=depth,
                truncated=truncated,
                _agent_token=self.agent_token,
            )

    def _retry_or_fail(self, entry: Entry, note: str, status: int | None, wait: float | None = None) -> None:
        if entry.attempts > self.max_retries:
            self.stats.errors += 1
            self.frontier.fail(entry.url, note, status)
            return
        if wait is None:
            wait = self.backoff * 2 ** (entry.attempts - 1) * random.uniform(0.8, 1.2)
        self.frontier.retry_later(entry.url, time.time() + min(wait, MAX_WAIT), note, status)

    async def _dispatch(self, page: Page, entry: Entry) -> None:
        for pattern, handler in self._routes:
            if pattern is not None and not pattern.search(page.url):
                continue
            async for out in _results(handler(page)):
                if isinstance(out, Follow):
                    self.enqueue(out.url, entry.depth + 1, base=page.final_url, priority=out.priority, parent=page.url)
                elif isinstance(out, str):
                    self.enqueue(out, entry.depth + 1, base=page.final_url, parent=page.url)
                elif isinstance(out, dict):
                    self.stats.items += 1
                    for sink in self._item_sinks:
                        await _maybe_await(sink(out))
                elif out is not None:
                    raise TypeError(f"handlers yield dicts, URLs or Follow, not {type(out).__name__}")


def _nofollow(page: Page) -> bool:
    header = page.headers.get("x-robots-tag", "").lower()
    return "nofollow" in header or "none" in header or page.html.nofollow


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _results(value: Any) -> AsyncIterator[Any]:
    """Accept a handler written as a plain function, coroutine, generator or async generator."""
    if inspect.isasyncgen(value):
        async for item in value:
            yield item
        return
    value = await _maybe_await(value)
    if value is None:
        return
    if isinstance(value, (dict, str, Follow)):
        yield value
        return
    for item in value:
        yield item


def retry_after(header: str | None, *, default: float) -> float:
    """Seconds to wait from a Retry-After header (a number or an HTTP date), capped at an hour."""
    if not header:
        return default
    header = header.strip()
    if header.isdigit():
        return min(float(header), MAX_WAIT)
    try:
        when = email.utils.parsedate_to_datetime(header)
    except (TypeError, ValueError):
        return default
    return min(max(0.0, when.timestamp() - time.time()), MAX_WAIT)
