"""The crawler: a pool of workers pulling from the frontier, paced per host, checked against robots.txt."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import email.utils
import fnmatch
import functools
import inspect
import json
import logging
import random
import re
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from types import TracebackType
from typing import Any

import httpx

from ._version import __version__
from .frontier import Entry, Frontier
from .html import HtmlDoc, parse_html
from .politeness import HostGate
from .robots import RobotsCache, product_token
from .urls import host_matches, host_of, normalize, normalize_host, origin, path_and_query

log = logging.getLogger("rb_butler")

DEFAULT_USER_AGENT = f"butler/{__version__} (+https://github.com/ryanputraa/rb-butler)"
REDIRECTS = {301, 302, 303, 307, 308}
#: Never wait longer than this for one host, whatever Crawl-delay or Retry-After say.
MAX_WAIT = 3600.0
#: Longer URLs are almost always generated (session ids, endless filters), so they aren't queued.
MAX_URL_LENGTH = 2048
HTML_TYPES = ("text/html", "application/xhtml+xml")

_CHARSET = re.compile(r"""charset\s*=\s*["']?([\w.:-]+)""", re.I)
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([\w.:-]+)""", re.I)
_BOMS = ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"))
#: X-Robots-Tag directives, to tell "nofollow" from a "botname: nofollow" prefix.
_ROBOTS_DIRECTIVES = {
    "all",
    "noindex",
    "nofollow",
    "none",
    "noarchive",
    "nosnippet",
    "notranslate",
    "noimageindex",
    "nocache",
    "indexifembedded",
    "unavailable_after",
    "max-snippet",
    "max-image-preview",
    "max-video-preview",
}


class _Interrupted(Exception):
    """Raised inside a wait for a host when the crawl is asked to stop."""


@dataclass(frozen=True)
class Follow:
    """Yield this from a handler to queue a URL (relative URLs resolve against the page)."""

    url: str
    priority: int = 0


@dataclass
class Page:
    """A fetched response, as handlers see it.

    ``discarded`` is True when the body wasn't downloaded because its content type isn't one the
    crawler was asked for; ``truncated`` when it was cut off at ``max_bytes``.
    """

    url: str
    final_url: str
    status: int
    headers: httpx.Headers
    content: bytes
    depth: int
    truncated: bool = False
    discarded: bool = False
    _agent_token: str = ""

    @property
    def content_type(self) -> str:
        value: str = self.headers.get("content-type", "")
        return value.split(";", 1)[0].strip().lower()

    @property
    def is_html(self) -> bool:
        return self.content_type in HTML_TYPES

    @property
    def encoding(self) -> str:
        """The character set: a byte-order mark, then the Content-Type header, then a ``<meta>``
        tag in the first kilobyte of an HTML page, then UTF-8."""
        for bom, name in _BOMS:
            if self.content.startswith(bom):
                return name
        match = _CHARSET.search(self.headers.get("content-type", ""))
        if match is None and self.is_html:
            meta = _META_CHARSET.search(self.content[:1024])
            if meta:
                codec = _codec(meta.group(1).decode("ascii"))
                # The tag was found by reading the bytes as ASCII, so the page can't be UTF-16 or
                # UTF-32; the HTML standard reads such a declaration as UTF-8.
                return "utf-8" if codec.startswith(("utf-16", "utf-32")) else codec
        return _codec(match.group(1)) if match else "utf-8"

    @functools.cached_property
    def text(self) -> str:
        content = self.content
        for bom, name in _BOMS:
            if content.startswith(bom) and name == self.encoding:
                content = content[len(bom) :]
        return content.decode(self.encoding, errors="replace")

    @functools.cached_property
    def html(self) -> HtmlDoc:
        return parse_html(self.text if self.is_html else "", self.final_url, self._agent_token)

    @property
    def robots(self) -> frozenset[str]:
        """Robots directives for this crawler from the X-Robots-Tag header and robots meta tags."""
        directives = set(self.html.robots)
        for value in self.headers.get_list("x-robots-tag"):
            name, colon, rest = value.partition(":")
            name = name.strip().lower()
            if colon and name not in _ROBOTS_DIRECTIVES and " " not in name:
                if name != self._agent_token:
                    continue  # "otherbot: noindex" is for another crawler
                value = rest
            directives.update(t.strip().lower() for t in value.split(","))
        directives.discard("")
        return frozenset(directives)

    @property
    def nofollow(self) -> bool:
        """True when the page asks crawlers not to follow its links."""
        return bool({"nofollow", "none"} & self.robots)

    def json(self) -> Any:
        return json.loads(self.content)


def _codec(name: str) -> str:
    try:
        codec = codecs.lookup(name).name
        # Python also has codecs that aren't character sets (hex, zlib) or can't decode leniently
        # (idna, undefined); decoding a page with one would raise.
        b"a".decode(codec, "replace")
    except (LookupError, UnicodeError):
        return "utf-8"
    return codec


Handler = Callable[[Page], Any]
ItemSink = Callable[[dict[str, Any]], Any]
PageSink = Callable[[Page], Any]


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
        content_types: Iterable[str] | None = None,
        concurrency: int = 8,
        per_host: int = 1,
        delay: float = 1.0,
        timeout: float = 30.0,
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
        self.allowed_domains: frozenset[str] | None = None
        if allowed_domains is not None:
            # IPv6 literals in either spelling, compared without brackets as host_of() gives them.
            domains = {
                normalize_host(d.strip().lstrip(".").removeprefix("[").removesuffix("]")) for d in allowed_domains
            }
            if None in domains:
                raise ValueError(f"not a domain name: {sorted(d for d in allowed_domains)}")
            self.allowed_domains = frozenset(d.strip("[]") for d in domains if d) or None
        self.include = [re.compile(p) for p in include]
        self.exclude = [re.compile(p) for p in exclude]
        self.max_depth = max_depth
        self.max_pages = max_pages
        self.follow_links = follow_links
        self.obey_nofollow = obey_nofollow
        self.content_types = tuple(t.strip().lower() for t in content_types) if content_types is not None else None
        self.concurrency = max(1, concurrency)
        self.delay = max(0.0, delay)
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_retries = max_retries
        self.backoff = backoff
        self.transport = transport
        self.gate = HostGate(per_host=per_host, sleep=self._sleep)
        self._owns_frontier = not isinstance(state, Frontier)
        self.frontier = state if isinstance(state, Frontier) else Frontier(state or ":memory:")
        self.stats = CrawlStats()
        self._routes: list[tuple[re.Pattern[str] | None, Handler]] = []
        self._item_sinks: list[ItemSink] = []
        self._page_sinks: list[PageSink] = []
        self._domains_from_seeds: set[str] = set()
        self._stop = False
        self._stopping: asyncio.Event | None = None
        self._wake: asyncio.Event | None = None
        self._robots: RobotsCache | None = None
        self._requests = 0
        self._inflight = 0

    def close(self) -> None:
        """Close the state file, unless it was passed in as a :class:`Frontier`."""
        if self._owns_frontier:
            self.frontier.close()

    def __enter__(self) -> Crawler:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    # -- registration --------------------------------------------------------------------------

    def route(self, pattern: str | None = None) -> Callable[[Handler], Handler]:
        """Register a handler for pages whose URL matches ``pattern`` (a regex; None matches all)."""

        def register(fn: Handler) -> Handler:
            self._routes.append((re.compile(pattern) if pattern else None, fn))
            return fn

        return register

    def on_item(self, fn: ItemSink) -> ItemSink:
        """Called with every item (dict) a handler yields."""
        self._item_sinks.append(fn)
        return fn

    def on_page(self, fn: PageSink) -> PageSink:
        """Called for every fetched page, whatever its status: for logs, audits and reports."""
        self._page_sinks.append(fn)
        return fn

    # -- scope ---------------------------------------------------------------------------------

    def in_scope(self, url: str, depth: int) -> bool:
        if self.max_depth is not None and depth > self.max_depth:
            return False
        domains = self.allowed_domains or frozenset(self._domains_from_seeds)
        if domains and not host_matches(host_of(url), domains):
            return False
        if self.include and not any(p.search(url) for p in self.include):
            return False
        return not any(p.search(url) for p in self.exclude)

    def enqueue(
        self, url: str, depth: int, *, base: str | None = None, priority: int = 0, parent: str | None = None
    ) -> bool:
        """Queue ``url`` if it is in scope and new. True when it was added."""
        target = normalize(url, base)
        if target is None:
            return False
        if len(target) > MAX_URL_LENGTH or not self.in_scope(target, depth):
            self.stats.out_of_scope += 1
            return False
        return self.frontier.add(target, depth, priority=priority, parent=parent)

    def wants(self, content_type: str) -> bool:
        """Whether a body of this content type should be downloaded (see ``content_types``)."""
        if self.content_types is None or not content_type:
            return True
        return any(fnmatch.fnmatchcase(content_type, pattern) for pattern in self.content_types)

    # -- running -------------------------------------------------------------------------------

    async def run(self, seeds: Iterable[str] = ()) -> CrawlStats:
        """Crawl until the queue is empty, ``max_pages`` is reached or :meth:`stop` is called.

        With a state file, URLs left in progress by an earlier run that was killed go back in the
        queue first, and seeds that were already crawled are not crawled again.
        """
        started = time.monotonic()
        self._stop = False
        self._stopping = asyncio.Event()
        self._wake = asyncio.Event()
        self._requests = 0
        self._inflight = 0
        resumed = self.frontier.resume()
        if resumed:
            log.info("resuming: %d URLs were in progress", resumed)
        # A state file from an earlier run keeps that run's scope: its seeds, and the www. or bare
        # domain a seed redirected to, even when those seeds aren't fetched again.
        self._domains_from_seeds |= self.frontier.seed_hosts()
        normals = []
        for seed in seeds:
            normal = normalize(seed)
            if normal is None:
                raise ValueError(f"not an http(s) URL: {seed}")
            normals.append(normal)
            self._domains_from_seeds.add(host_of(normal))
        with self.frontier.transaction():
            for normal in normals:
                if self.in_scope(normal, 0):
                    self.frontier.add(normal, 0, priority=1)
                else:
                    log.warning("seed %s is outside the crawl's scope", normal)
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
            workers = [asyncio.create_task(self._worker()) for _ in range(self.concurrency)]
            try:
                await asyncio.gather(*workers)
            finally:
                for w in workers:
                    w.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
        self.stats.elapsed = time.monotonic() - started
        return self.stats

    def stop(self) -> None:
        """Finish the requests in flight and return from :meth:`run`; the frontier keeps the rest.

        Safe to call from a signal handler or a handler. URLs waiting for their host's turn are
        put back in the queue rather than waited for.
        """
        self._stop = True
        if self._stopping is not None:
            self._stopping.set()
        if self._wake is not None:
            self._wake.set()

    async def _sleep(self, seconds: float) -> None:
        if self._stopping is None:  # pragma: no cover - the gate is only used inside run()
            await asyncio.sleep(seconds)
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stopping.wait(), timeout=seconds)
            raise _Interrupted

    def _budget_spent(self) -> bool:
        return self.max_pages is not None and self._requests >= self.max_pages

    def _busy_hosts(self) -> set[str]:
        busy = self.gate.busy()
        if self._robots is not None:
            # While a host's robots.txt is being fetched, its other URLs would only queue up behind it.
            busy |= {host_of(o) for o in self._robots.fetching()}
        return busy

    async def _worker(self) -> None:
        assert self._wake is not None
        while not self._stop and not self._budget_spent():
            entry = self.frontier.claim(self._busy_hosts())
            if entry is None:
                if self._inflight == 0 and self.frontier.next_ready_at() is None:  # nothing left at all
                    self._stop = True
                    self._wake.set()
                    break
                await self._idle()
                continue
            self._inflight += 1
            try:
                await self._visit(entry)
            except _Interrupted:
                self.frontier.release(entry.url)
            except asyncio.CancelledError:
                self.frontier.release(entry.url)  # cancelled before it finished: it goes back in the queue
                raise
            except Exception as e:  # a bug in a handler shouldn't kill the crawl
                log.exception("error on %s", entry.url)
                self.stats.errors += 1
                self.frontier.fail(entry.url, f"{type(e).__name__}: {e}")
            finally:
                self._inflight -= 1
                self._wake.set()

    async def _idle(self) -> None:
        """Wait until something might be claimable: a page finished, a retry or a host came free."""
        assert self._wake is not None
        wait = 1.0
        ready = self.frontier.next_ready_at()
        if ready is not None:
            wait = min(wait, max(0.0, ready - time.time()))
        busy = [self.gate.ready_at(h) - time.monotonic() for h in self.gate.busy()]
        if busy:
            wait = min(wait, max(0.0, min(busy)))
        self._wake.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), timeout=max(wait, 0.005))

    async def _visit(self, entry: Entry) -> None:
        assert self._robots is not None
        url = entry.url
        home = origin(url)
        robots = await self._robots.get(home)
        if robots.unreachable:
            # Not a "no": the site couldn't say. Come back when robots.txt is due to be fetched again.
            wait = self._robots.expires_in(home)
            log.warning("%s: %s; will try again in %.0f s", home, robots.reason, wait)
            self._retry_or_fail(entry, robots.reason or "robots.txt unreachable", None, wait)
            return
        if not robots.can_fetch(self.user_agent, path_and_query(url)):
            self.stats.blocked_by_robots += 1
            self.frontier.skip(url, "robots.txt")
            return
        delay = self.delay
        crawl_delay = robots.crawl_delay(self.user_agent)
        if crawl_delay is not None:
            delay = max(delay, min(crawl_delay, MAX_WAIT))

        host = host_of(url)
        async with self.gate.slot(host, delay):
            if self._budget_spent() or self._stop:
                self.frontier.release(url)
                return
            self._requests += 1
            try:
                async with asyncio.timeout(self.timeout):
                    page = await self._fetch(url, entry.depth)
            except (httpx.HTTPError, TimeoutError) as e:
                note = f"{type(e).__name__}: {e}".rstrip(": ") if str(e) else type(e).__name__
                self._retry_or_fail(entry, note, None)
                return
            except httpx.InvalidURL as e:
                # httpx raises this for a redirect to something like "mailto:", even unfollowed.
                # Asking again would get the same answer.
                self.stats.errors += 1
                self.frontier.fail(url, f"InvalidURL: {e}")
                return
        self.stats.fetched += 1
        self.stats.statuses[page.status] += 1
        for sink in self._page_sinks:
            await _maybe_await(sink(page))

        status = page.status
        if status in REDIRECTS:
            location = page.headers.get("location")
            with self.frontier.transaction():  # the target is queued if and only if this is done
                if location:
                    self._follow_redirect(entry, location)
                self.frontier.done(url, status, f"redirect to {location}")
            return
        if status in (429, 503):
            wait = retry_after(page.headers.get("retry-after"), default=self.backoff * 2 ** (entry.attempts - 1))
            self.gate.back_off(host, wait)
            self._retry_or_fail(entry, f"HTTP {status}", status, wait)
            return
        if status >= 500:
            self._retry_or_fail(entry, f"HTTP {status}", status)
            return
        if not 200 <= status < 300:
            self.frontier.done(url, status, f"HTTP {status}")
            return

        self.gate.forgive(host)
        if page.discarded:
            self.frontier.done(url, status, f"not downloaded: {page.content_type}")
            return
        if self.follow_links and page.is_html and not (self.obey_nofollow and page.nofollow):
            with self.frontier.transaction():
                for link in page.html.links:
                    if not (self.obey_nofollow and link.nofollow):
                        self.enqueue(link.url, entry.depth + 1, parent=url)
        await self._dispatch(page, entry)
        # Marked done only now: if the process dies before this, the page is fetched again on
        # resume, so its links and items are never lost (they may be produced twice instead).
        self.frontier.done(url, status, "truncated" if page.truncated else None)

    def _follow_redirect(self, entry: Entry, location: str) -> None:
        target = normalize(location, entry.url)
        if target is None:
            return
        if entry.depth == 0 and self.allowed_domains is None:
            # A seed that moves between example.com and www.example.com keeps its site in scope.
            old, new = host_of(entry.url), host_of(target)
            if old.removeprefix("www.") == new.removeprefix("www.") and new not in self._domains_from_seeds:
                log.info("seed %s redirects to %s; following it there", entry.url, new)
                self._domains_from_seeds.add(new)
        # The target goes through the same scope and robots checks as any other URL.
        self.enqueue(target, entry.depth, priority=entry.priority, parent=entry.url)

    async def _fetch(self, url: str, depth: int) -> Page:
        async with self._client.stream("GET", url) as response:
            page = Page(
                url=url,
                final_url=str(response.url),
                status=response.status_code,
                headers=response.headers,
                content=b"",
                depth=depth,
                _agent_token=self.agent_token,
            )
            if not 200 <= response.status_code < 300:
                return page
            if not self.wants(page.content_type):
                page.discarded = True
                return page
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > self.max_bytes:
                    page.truncated = True
                    del body[self.max_bytes :]
                    break
            page.content = bytes(body)
            return page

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
    if when.tzinfo is None:  # "-0000" parses as naive, but HTTP dates are always UTC
        when = when.replace(tzinfo=UTC)
    return min(max(0.0, when.timestamp() - time.time()), MAX_WAIT)
